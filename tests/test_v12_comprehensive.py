"""Suite integral V1.2: liquidez M15/EQH/EQL, barridos/rechazos M1, ORB hasta 16:00 NY, SL post-breakout, ticks mismo-ms, integridad, embudo y UI API."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from nanoliquidity.accounting import AccountingService
from nanoliquidity.backtest import BacktestStore, get_backtest_setup_chart
from nanoliquidity.chart_export import build_visual_audit_zip, render_trade_png
from nanoliquidity.clock import VirtualClock
from nanoliquidity.dashboard_api import create_app, hash_password
from nanoliquidity.db import Database
from nanoliquidity.history_downloader import (
    HistoryWarehouse,
    _audit_symbol_ticks,
    _classify_discontinuity_reason,
)
from nanoliquidity.liquidity import (
    compute_m15_structural_and_equal_levels,
    compute_sessions_and_liquidity,
    consolidate_levels_within_ticks,
)
from nanoliquidity.models import (
    Bar,
    ENGINE_VERSION,
    LevelStatus,
    LiquidityLevel,
    ModalityId,
    QuoteTick,
    RejectionCode,
    SetupState,
    Side,
    StructureBias,
)
from nanoliquidity.parity import RuntimeEventAdapter
from nanoliquidity.risk import evaluate_trade_plan
from nanoliquidity.strategy_liquidity import LiquidityHunterEngine
from nanoliquidity.strategy_orb import NasdaqORBEngine
from nanoliquidity.time_utils import TZ_NY, UTC
from nanoliquidity.virtual_broker import VirtualBrokerConfig, VirtualBrokerGateway
from tests.conftest import default_nas_spec, default_xau_spec, make_bar
from tests.test_backtest_and_parity import _write_bars_to_warehouse
from tests.test_strategy_liquidity import _h1_bars


def test_v12_session_day_completeness_and_m15_eqh_eql_lifecycle(temp_env):
    _, _, cfg, gw = temp_env
    # 1) Día operativo previo completo (2026-12-03: 02 17:00 NY -> 03 17:00 NY) + sesión Asia completa (>=95%)
    prev_start = int(datetime(2026, 12, 2, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    today_open = int(datetime(2026, 12, 3, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    asia_end = int(datetime(2026, 12, 4, 2, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())

    # Solo 15 barras del día previo (< 80%) -> no publica PDH/PDL
    partial_day_bars = [make_bar("XAUUSD", "M5", prev_start + i * 300, 3710.0, 3720.0, 3700.0, 3712.0) for i in range(15)]
    sess_inc, lvls_inc = compute_sessions_and_liquidity("XAUUSD", partial_day_bars, today_open + 600, 0.01, 20, {})
    assert not any(lv.level_type in ("PDH", "PDL") for lv in lvls_inc)

    # Día previo completo + Asia completa + Londres incompleta (solo 3 barras)
    full_bars = []
    t = prev_start
    while t < asia_end:
        full_bars.append(make_bar("XAUUSD", "M5", t, 3710.0, 3750.0 if t < today_open else 3732.0, 3695.0 if t < today_open else 3708.0, 3715.0))
        t += 300
    # Londres empieza en asia_end; agregamos solo 3 barras -> < 95%
    for k in range(3):
        full_bars.append(make_bar("XAUUSD", "M5", asia_end + k * 300, 3715.0, 3722.0, 3712.0, 3718.0))

    # 2) Velas M15 formando 2 Swing Highs iguales alrededor de 3740.00 (separación 6 velas M15) con TTL 24h
    m15_t0 = today_open - 12 * 900
    m15_bars = []
    m15_prices = [
        (3725, 3730, 3722, 3728), (3728, 3735, 3726, 3733),
        (3733, 3740.0, 3732, 3736),  # Pivot 1 High = 3740.0
        (3736, 3737, 3729, 3731), (3731, 3734, 3725, 3727),
        (3727, 3733, 3724, 3730), (3730, 3736, 3728, 3734),
        (3734, 3738, 3732, 3736),
        (3736, 3740.15, 3734, 3737),  # Pivot 2 High = 3740.15 (dentro de tolerancia 5% mediana ~0.45)
        (3737, 3738, 3730, 3732), (3732, 3735, 3726, 3729),  # Confirma Pivot 2 aquí!
    ]
    for i, px in enumerate(m15_prices):
        m15_bars.append(make_bar("XAUUSD", "M15", m15_t0 + i * 900, *px))

    ref_ts = m15_bars[-1].close_time
    # Testear sin mirar al futuro antes de confirmar Pivot 2
    eq_early = compute_m15_structural_and_equal_levels("XAUUSD", m15_bars[:-1], m15_bars[-2].close_time, 0.01)
    assert not any(lv.level_type == "M15_EQUAL_HIGHS" for lv in eq_early)

    sess_ok, lvls_ok = compute_sessions_and_liquidity(
        "XAUUSD",
        full_bars,
        max(ref_ts, asia_end + 900),
        0.01,
        20,
        {},
        m15_bars=m15_bars,
        cfg=cfg["strategy_liquidity"],
    )
    assert any(lv.level_type == "PDH" and lv.price == 3750.0 for lv in lvls_ok)
    assert any(lv.level_type == "ASIA_HIGH" and lv.price == 3732.0 for lv in lvls_ok)
    assert not any(lv.level_type == "LONDON_HIGH" for lv in lvls_ok)
    eqh = [lv for lv in lvls_ok if lv.level_type == "M15_EQUAL_HIGHS"]
    assert len(eqh) == 1
    assert eqh[0].zone_low == 3740.0 and eqh[0].zone_high == 3740.15
    assert eqh[0].expires_at_utc is not None

    # Expiración 24h TTL de M15: niveles expirados dejan de publicarse como vigentes
    _, lvls_exp = compute_sessions_and_liquidity(
        "XAUUSD",
        full_bars,
        eqh[0].expires_at_utc + 60,
        0.01,
        20,
        {lv.level_id: lv for lv in lvls_ok},
        m15_bars=m15_bars,
        cfg=cfg["strategy_liquidity"],
    )
    assert not any(lv.level_id == eqh[0].level_id for lv in lvls_exp)

    # Consolidación prioriza DAILY > SESSION > M15_EQUAL > M15_STRUCTURE
    c_daily = LiquidityLevel("D1", "XAUUSD", "PDH", "HIGH", 3750.0, 100, 100, "PREV", "2026-12-03", category="DAILY")
    c_m15 = LiquidityLevel("M1", "XAUUSD", "M15_SWING_HIGH", "HIGH", 3750.05, 200, 200, "M15", "2026-12-03", category="M15_STRUCTURE")
    merged = consolidate_levels_within_ticks([c_m15, c_daily], tick_size=0.01, max_ticks=20)
    assert len(merged) == 1
    assert merged[0].level_type == "PDH"
    assert "M15_SWING_HIGH" in merged[0].merged_labels

    # Riesgo: M15_STRUCTURE intermedio queda registrado en intermediate_refs sin bloquear target PDH >= 4R
    m15_mid = LiquidityLevel("MID", "XAUUSD", "M15_SWING_HIGH", "HIGH", 3712.0, asia_end - 3600, asia_end - 3600, "M15", "2026-12-04", category="M15_STRUCTURE")
    pdh_far = LiquidityLevel("PDH_F", "XAUUSD", "PDH", "HIGH", 3760.0, asia_end - 7200, asia_end - 7200, "PREV", "2026-12-03", category="DAILY")
    q = QuoteTick("XAUUSD", asia_end + 10, (asia_end + 10) * 1000, 3704.9, 3705.0)
    plan = evaluate_trade_plan(gw, cfg, default_xau_spec(), q, Side.BUY, 3699.0, [m15_mid, pdh_far], 10000.0, 25.0, asia_end + 10)
    assert plan.approved is True
    assert plan.target_level is not None and plan.target_level.level_id == "PDH_F"
    assert len(plan.intermediate_structural_refs) == 1 and plan.intermediate_structural_refs[0]["level_id"] == "MID"


def test_v12_gold_rejection_50pct_wick_dedup_reentry_and_zero_range(temp_env):
    _, _, cfg, _ = temp_env
    eng = LiquidityHunterEngine(cfg)
    t0 = int(datetime(2026, 12, 4, 8, 30, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    h1_bull = _h1_bars("BULLISH")
    m5 = [make_bar("XAUUSD", "M5", t0 - (10 - i) * 300, 3703.0, 3705.0, 3701.0, 3703.5) for i in range(10)]
    lvl_eq = LiquidityLevel(
        "EQL_1", "XAUUSD", "M15_EQUAL_LOWS", "LOW", 3700.0, t0 - 3600, t0 - 3600, "M15", "2026-12-04",
        category="M15_EQUAL_LEVELS", zone_low=3699.9, zone_high=3700.1,
    )
    lvls = [lvl_eq, LiquidityLevel("PDH_T", "XAUUSD", "PDH", "HIGH", 3760.0, t0 - 3600, t0 - 3600, "PREV", "2026-12-03", category="DAILY")]

    # Barra rango cero (high == low) + barra con mecha < 50% no disparan rechazo
    m1 = [
        make_bar("XAUUSD", "M1", t0 - 180, 3702.0, 3702.5, 3701.0, 3702.0),
        make_bar("XAUUSD", "M1", t0 - 120, 3701.0, 3701.0, 3701.0, 3701.0),  # Zero range seguro
        make_bar("XAUUSD", "M1", t0 - 60, 3701.5, 3702.0, 3700.0, 3700.4),   # Mecha inferior = 0.4 / 2.0 = 20% < 50%
    ]
    eng.process_closed_bars(m5, m1, h1_bull, lvls, 0.01, m1[-1].close_time)
    # Barra < 50% mecha queda auditada como SETUP_INVALIDATED (REJECTION_WICK_TOO_SMALL); cero setups vigentes
    assert all(
        s.state == SetupState.SETUP_INVALIDATED and s.rejection_code == RejectionCode.REJECTION_WICK_TOO_SMALL.value
        for s in eng.active_setups.values()
    )

    # Vela de RECHAZO válida: toca zona (low=3699.95 >= zone_low), close 3701.6 > 3700.1, mecha inferior = 71.4% >= 50%
    b_rej = make_bar("XAUUSD", "M1", t0, 3701.2, 3701.7, 3699.95, 3701.6)
    m1.append(b_rej)
    eng.process_closed_bars(m5, m1, h1_bull, lvls, 0.01, b_rej.close_time)
    waiting = [s for s in eng.active_setups.values() if s.state == SetupState.WAITING_CONFIRMATION]
    assert len(waiting) == 1  # Nunca duplica SWEEP + REJECTION para el mismo evento
    st_rej = waiting[0]
    assert st_rej.setup_type == "LIQUIDITY_REJECTION"
    assert st_rej.wick_ratio is not None and st_rej.wick_ratio >= 0.50

    # Si otra barra toca sin haber salido de la zona todavía y aún esperando confirmación, NO genera segundo setup duplicado
    b_mid = make_bar("XAUUSD", "M1", t0 + 60, 3701.5, 3701.6, 3700.0, 3701.2)
    m1.append(b_mid)
    eng.process_closed_bars(m5, m1, h1_bull, lvls, 0.01, b_mid.close_time)
    assert len([s for s in eng.active_setups.values() if s.state == SetupState.WAITING_CONFIRMATION]) == 1

    # Confirmación alcista rompe b_rej.high (3701.7) -> emite exactamente 1 señal LIQUIDITY_REJECTION
    b_conf = make_bar("XAUUSD", "M1", t0 + 120, 3701.2, 3702.6, 3701.0, 3702.4)
    m1.append(b_conf)
    sigs, _, _ = eng.process_closed_bars(m5, m1, h1_bull, lvls, 0.01, b_conf.close_time)
    assert len(sigs) == 1
    assert sigs[0].setup_type == "LIQUIDITY_REJECTION"
    assert sigs[0].wick_ratio >= 0.50
    assert sigs[0].sl_price == 3699.94
    assert lvl_eq.status == LevelStatus.CONSUMED


def test_v12_nasdaq_orb_1600_early_close_no_dup_rearm_and_post_breakout_sl(temp_env):
    _, _, cfg, _ = temp_env
    eng = NasdaqORBEngine(cfg)
    ny_or = int(datetime(2026, 12, 3, 9, 30, tzinfo=TZ_NY).astimezone(UTC).timestamp())

    # OR 09:30..09:45: ORH=21030, ORL=21005. Pivote PRE-BREAKOUT en 20600 (430 pts abajo!) NO puede ser SL!
    m5 = [
        make_bar("NAS100", "M5", ny_or - 3 * 300, 20700.0, 20720.0, 20680.0, 20700.0),
        make_bar("NAS100", "M5", ny_or - 2 * 300, 20700.0, 20705.0, 20620.0, 20640.0),
        make_bar("NAS100", "M5", ny_or - 1 * 300, 20640.0, 20660.0, 20600.0, 20650.0),  # Pre-breakout low 20600
        make_bar("NAS100", "M5", ny_or + 0 * 300, 21010.0, 21022.0, 21005.0, 21018.0),
        make_bar("NAS100", "M5", ny_or + 1 * 300, 21018.0, 21030.0, 21010.0, 21024.0),
        make_bar("NAS100", "M5", ny_or + 2 * 300, 21024.0, 21028.0, 21012.0, 21025.0),
    ]
    m1 = [make_bar("NAS100", "M1", ny_or + i * 60, 21015.0, 21030.0 if i == 2 else 21024.0, 21005.0 if i == 10 else 21010.0, 21020.0) for i in range(15)]

    # Tarde NY (14:00 NY > 11:00 NY antigua, dentro de 16:00 NY): primer breakout M5 falla re-cerrando dentro (rearm_ready -> True tras regreso)
    t_1400 = int(datetime(2026, 12, 3, 14, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    b_bo1 = make_bar("NAS100", "M5", t_1400, 21025.0, 21045.0, 21024.0, 21042.0)
    m5.append(b_bo1)
    st, _, _ = eng.process_closed_bars(m5, m1, [], 0.1, b_bo1.close_time)
    assert st.status == "COMPLETE" and len(eng.active_setups) == 1

    # Cierre consecutivo fuera de OR NO duplica breakout
    b_bo_dup = make_bar("NAS100", "M5", t_1400 + 300, 21042.0, 21048.0, 21038.0, 21046.0)
    m5.append(b_bo_dup)
    eng.process_closed_bars(m5, m1, [], 0.1, b_bo_dup.close_time)
    assert len(eng.active_setups) == 1

    # Cierre de regreso DENTRO del OR (21020 <= 21030): invalida breakout 1 y re-arma el detector
    b_inside = make_bar("NAS100", "M5", t_1400 + 600, 21046.0, 21047.0, 21018.0, 21020.0)
    m5.append(b_inside)
    eng.process_closed_bars(m5, m1, [], 0.1, b_inside.close_time)
    assert eng.rearm_ready[("2026-12-03", "BUY")] is True

    # Nuevo breakout limpio a las 14:15 NY -> retesteo M1 (21028) + gatillo M1 (21034)
    b_bo2 = make_bar("NAS100", "M5", t_1400 + 900, 21020.0, 21042.0, 21019.0, 21040.0)
    m5.append(b_bo2)
    eng.process_closed_bars(m5, m1, [], 0.1, b_bo2.close_time)
    m1.extend([
        make_bar("NAS100", "M1", b_bo2.close_time + 0, 21040.0, 21041.0, 21028.0, 21029.0),
        make_bar("NAS100", "M1", b_bo2.close_time + 60, 21029.0, 21036.0, 21028.5, 21035.0),
    ])
    _, sigs, _ = eng.process_closed_bars(m5, m1, [], 0.1, b_bo2.close_time + 120)
    assert len(sigs) == 1
    assert sigs[0].structural_pivot_used is None
    assert sigs[0].sl_before_margin == 21028.0  # Nunca toma el pivote pre-breakout de 20600!
    assert sigs[0].sl_audit["sl_distance_pts"] < 15.0

    # Verificar cierre anticipado conocido US (Black Friday 2026-11-27 NAS100 cierra 13:15 NY)
    eng_ec = NasdaqORBEngine(cfg)
    ec_or = int(datetime(2026, 11, 27, 9, 30, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    ec_m1 = [make_bar("NAS100", "M1", ec_or + i * 60, 21010.0, 21030.0 if i == 1 else 21020.0, 21000.0 if i == 5 else 21005.0, 21015.0) for i in range(15)]
    ec_1305 = int(datetime(2026, 11, 27, 13, 5, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    st_pre_ec, _, _ = eng_ec.process_closed_bars([], ec_m1, [], 0.1, ec_1305)
    assert st_pre_ec.status == "COMPLETE"
    ec_1320 = int(datetime(2026, 11, 27, 13, 20, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    st_ec, sigs_ec, _ = eng_ec.process_closed_bars([], ec_m1, [], 0.1, ec_1320)
    assert st_ec.status == "WINDOW_CLOSED" and sigs_ec == []


def test_v12_virtual_broker_same_ms_tick_causality_and_buy_sell_symmetry():
    t0 = int(datetime(2026, 12, 3, 10, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    t0_ms = t0 * 1000
    specs = {"XAUUSD": default_xau_spec(), "NAS100": default_nas_spec()}

    # Fill en t0_ms, luego DOS ticks compartiendo exactamente el MISMO milisegundo t0_ms + 1 (seq 1 normal, seq 2 rompe SL)
    xau_ticks = {
        "time_msc": np.array([t0_ms, t0_ms + 1, t0_ms + 1], dtype=np.int64),
        "bid": np.array([3700.00, 3700.20, 3694.50], dtype=np.float64),
        "ask": np.array([3700.20, 3700.40, 3694.70], dtype=np.float64),
    }
    clk = VirtualClock(float(t0))
    vb = VirtualBrokerGateway(
        clock=clk,
        specs=specs,
        bars_by_sym_tf={("XAUUSD", "M1"): [make_bar("XAUUSD", "M1", t0 - 60, 3700, 3701, 3699, 3700)]},
        ticks_by_sym={"XAUUSD": xau_ticks},
        vb_cfg=VirtualBrokerConfig(initial_balance_usd=10000.0, latency_ms=0),
    )
    res = vb.order_send({"action": 1, "symbol": "XAUUSD", "volume": 0.1, "type": 0, "price": 3700.20, "sl": 3695.0, "tp": 3721.0, "magic": 26120101, "comment": "same_ms"})
    assert res.retcode == 10009
    vb.advance_to(float(t0) + 0.01)
    assert len(vb.positions) == 0  # El tick seq=2 del MISMO milisegundo disparó el SL causalmente
    close_d = [d for d in vb.deals if d.entry == 1][0]
    assert close_d.price == pytest.approx(3694.50, abs=1e-6)


def test_v12_integrity_audit_calendar_holidays_and_parity_optimizer(temp_env):
    tmp_path, _, _, _ = temp_env
    # Día hábil con hueco >3h SIN calendario -> UNVERIFIABLE_CLOSURE (jamás inventa feriado)
    t_biz0 = int(datetime(2026, 10, 14, 11, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    legit, cat, _ = _classify_discontinuity_reason(t_biz0, t_biz0 + 4 * 3600, symbol="NAS100", calendar_holidays=set())
    assert legit is False and cat == "UNVERIFIABLE_CLOSURE"

    # Viernes 12:55 NY NO marcado como early close -> no usa heurística >= 12:45
    t_fri = int(datetime(2026, 10, 16, 12, 55, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    legit_f, cat_f, _ = _classify_discontinuity_reason(t_fri, t_fri + 4 * 3600, symbol="NAS100", calendar_holidays=set())
    assert legit_f is False

    # Viernes Black Friday 2026-11-27 13:00 NY sí es early close verificable
    t_bf = int(datetime(2026, 11, 27, 12, 59, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    legit_ec, cat_ec, _ = _classify_discontinuity_reason(t_bf, t_bf + 5 * 3600, symbol="NAS100", calendar_holidays=set())
    assert legit_ec is True and cat_ec == "EARLY_CLOSE"

    # Auditoría de ticks separa mismo-ms legítimo de duplicados exactos y orden no monótono
    import pandas as pd
    t_p = tmp_path / "ticks_2026-12.parquet"
    t0 = int(datetime(2026, 12, 3, 14, 0, tzinfo=UTC).timestamp())
    df_t = pd.DataFrame([
        {"time_msc": t0 * 1000, "time_sec": t0, "bid": 3700.0, "ask": 3700.2, "flags": 0},
        {"time_msc": t0 * 1000, "time_sec": t0, "bid": 3700.1, "ask": 3700.3, "flags": 0},  # mismo_ms distinto
        {"time_msc": t0 * 1000, "time_sec": t0, "bid": 3700.1, "ask": 3700.3, "flags": 0},  # duplicado exacto
    ])
    df_t.to_parquet(t_p, index=False)
    df_m1 = pd.DataFrame([{"open_time": t0, "close_time": t0 + 60}])
    audit, _ = _audit_symbol_ticks("XAUUSD", [t_p], df_m1, set())
    assert audit["same_ms_distinct"] == 1
    assert audit["exact_duplicates"] == 1
    assert audit["non_monotonic"] == 0

    # RuntimeEventAdapter evita reevaluar ciclos ociosos sin cambio de vela ni setups/posiciones
    adapter = RuntimeEventAdapter()
    bars = {"XAUUSD": {"M1": [make_bar("XAUUSD", "M1", t0, 3700, 3701, 3699, 3700)]}, "NAS100": {"M1": []}}
    _, _, needs1 = adapter.classify_cycle_events(t0 + 60, bars, {}, False, False)
    assert needs1 is True  # Primer cierre observado
    _, _, needs2 = adapter.classify_cycle_events(t0 + 61, bars, {}, False, False)
    assert needs2 is False  # Tick sin cierre ni setup/posición activa -> salta evaluación pesada


def test_v12_funnel_breakdowns_rejected_setup_chart_api_and_zip(temp_env):
    tmp_path, cfg_path, cfg, gw = temp_env
    wh = HistoryWarehouse(cfg_path.parent / "data" / "history")
    store = BacktestStore(cfg_path.parent / "data" / "backtests")

    t_active = int(datetime(2026, 12, 3, 14, 0, tzinfo=UTC).timestamp())
    _write_bars_to_warehouse(
        wh,
        "XAUUSD",
        "M1",
        [make_bar("XAUUSD", "M1", t_active - 300 + i * 60, 3700.0 + i * 0.2, 3702.0 + i * 0.2, 3698.5, 3701.2) for i in range(25)],
    )
    _write_bars_to_warehouse(
        wh,
        "XAUUSD",
        "M15",
        [make_bar("XAUUSD", "M15", t_active - 7200 + i * 900, 3700.0, 3708.0, 3698.0, 3704.0) for i in range(15)],
    )

    run_dir = store.root / "bt_v12_test"
    run_dir.mkdir(parents=True, exist_ok=True)
    run_db = Database(run_dir / "run.sqlite3")
    with run_db.transaction(immediate=True) as conn:
        # 1 setup en warmup + 2 activos (1 ejecutado LIQUIDITY_REJECTION + 1 invalidado CONFIRMATION_TIMEOUT)
        conn.execute(
            """
            INSERT INTO setups(setup_id, modality, symbol, engine_type, direction, state, source_level_id, source_level_type, source_level_price,
                sweep_bar_time, sweep_extreme, mss_bar_time, mss_level, rejection_code, reason, created_utc, updated_utc, engine_version, setup_type, wick_ratio)
            VALUES
              ('st_warm', 'GOLD_LIQUIDITY_TREND', 'XAUUSD', 'MOTOR_A_LIQUIDITY', 'BUY', 'SETUP_INVALIDATED', 'L0', 'PDL', 3695.0, ?, 3694.0, ?, 3697.0, 'RECLAIM_TIMEOUT', 'warmup', '2026-12-01T10:00:00Z', '2026-12-01T10:02:00Z', '1.2.0', 'LIQUIDITY_SWEEP', NULL),
              ('st_rej_exec', 'GOLD_LIQUIDITY_FREE', 'XAUUSD', 'MOTOR_A_LIQUIDITY', 'BUY', 'SETUP_EXECUTED', 'EQL1', 'M15_EQUAL_LOWS', 3700.0, ?, 3699.8, ?, 3701.8, '', '', '2026-12-03T14:00:00Z', '2026-12-03T14:02:00Z', '1.2.0', 'LIQUIDITY_REJECTION', 0.68),
              ('st_rejected_chart', 'GOLD_LIQUIDITY_FREE', 'XAUUSD', 'MOTOR_A_LIQUIDITY', 'SELL', 'SETUP_INVALIDATED', 'PDH1', 'PDH', 3708.0, ?, 3708.5, NULL, 3706.0, 'CONFIRMATION_TIMEOUT', 'Sin ruptura M1 en 3 velas', '2026-12-03T14:05:00Z', '2026-12-03T14:08:00Z', '1.2.0', 'LIQUIDITY_SWEEP', NULL)
            """,
            (t_active - 86400, t_active - 86300, t_active, t_active + 120, t_active + 300),
        )
        conn.execute(
            """
            INSERT INTO positions(position_id, ticket, modality, magic, symbol, direction, volume, open_time_utc, close_time_utc, requested_entry, entry_price, exit_price, sl_initial, tp_initial, sl_current, tp_current, expected_rr, fill_rr, risk_usd, net_pnl, status, close_reason, duration_seconds, session_name, setup_id, engine_version, setup_type, updated_utc)
            VALUES(1, 1, 'GOLD_LIQUIDITY_FREE', 26120102, 'XAUUSD', 'BUY', 0.05, ?, ?, 3702.0, 3702.0, 3710.8, 3699.8, 3710.8, 3699.8, 3710.8, 4.0, 4.0, 25.0, 100.0, 'CLOSED', 'TP', 360, 'NUEVA_YORK', 'st_rej_exec', '1.2.0', 'LIQUIDITY_REJECTION', '2026-12-03T14:10:00Z')
            """,
            (t_active + 180, t_active + 540),
        )
        conn.execute(
            """
            INSERT INTO liquidity_levels(level_id, symbol, level_type, direction_side, price, formed_at_utc, available_from_utc, origin_session, operational_date, status, merged_labels_json, associated_setups_json, category, zone_low, zone_high)
            VALUES('EQL1', 'XAUUSD', 'M15_EQUAL_LOWS', 'LOW', 3700.0, ?, ?, 'M15', '2026-12-03', 'CONSUMED', '["M15_EQUAL_LOWS"]', '["st_rej_exec"]', 'M15_EQUAL_LEVELS', 3699.9, 3700.1)
            """,
            (t_active - 3600, t_active - 3600),
        )

    rep_json = {
        "engine_version": ENGINE_VERSION,
        "summary": {"run_id": "bt_v12_test", "start_utc": t_active, "closed_count": 1, "net_usd": 100.0, "engine_version": ENGINE_VERSION},
        "config": {"start_utc": t_active, "end_utc": t_active + 3600},
        "trades": run_db.query_all("SELECT * FROM positions"),
    }
    (run_dir / "report.json").write_text(json.dumps(rep_json), encoding="utf-8")
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO backtest_runs(run_id, status, phase, created_utc, updated_utc, start_utc, end_utc, warmup_start_utc, config_json, code_manifest_json, metrics_json, db_path, report_path) VALUES('bt_v12_test', 'COMPLETED', 'COMPLETADO', '2026-12-03T15:00:00Z', '2026-12-03T15:00:00Z', ?, ?, ?, ?, '{}', ?, ?, ?)",
            (t_active, t_active + 3600, t_active - 86400, json.dumps(rep_json["config"]), json.dumps(rep_json["summary"]), str(run_dir / "run.sqlite3"), str(run_dir / "report.json")),
        )
    run_db.close()

    # Autenticación + API endpoints V1.2
    live_db = Database(cfg["db_path"])
    with live_db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO auth_users VALUES('operador', ?, 'OWNER', '2026-12-06T00:00:00Z', '2026-12-06T00:00:00Z')",
            (hash_password("NanoV12Audit!"),),
        )
    app = create_app(cfg_path, gw_factory=lambda: gw)
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"username": "operador", "password": "NanoV12Audit!"}).status_code == 200

    # Embudo excluye warmup por defecto y separa Gold vs NASDAQ
    f_no_warm = client.get("/api/backtest/runs/bt_v12_test/funnel").json()
    assert f_no_warm["warmup_excluded"] is True
    assert f_no_warm["unique_setups_funnel"]["setups_total"] == 2
    assert f_no_warm["gold_funnel"]["rejections_detected"] == 1
    assert f_no_warm["gold_funnel"]["sweeps_detected"] == 1
    assert f_no_warm["gold_funnel"]["trades_closed"] == 1

    f_with_warm = client.get("/api/backtest/runs/bt_v12_test/funnel?include_warmup=true").json()
    assert f_with_warm["warmup_excluded"] is False
    assert f_with_warm["unique_setups_funnel"]["setups_total"] == 3

    # Reconstrucción visual de SETUP RECHAZADO
    sc_resp = client.get("/api/backtest/runs/bt_v12_test/setups/st_rejected_chart/chart?timeframe=M1")
    assert sc_resp.status_code == 200
    sc_data = sc_resp.json()
    assert sc_data["is_setup_reconstruction"] is True
    assert sc_data["selected_setup"]["rejection_code"] == "CONFIRMATION_TIMEOUT"
    assert len(sc_data["bars"]) > 0

    # PNG con zonas EQH/EQL + ZIP auditoría visual con extended_breakdowns
    png_bytes = render_trade_png(
        {
            "symbol": "XAUUSD",
            "timeframe": "M15",
            "modality": "GOLD_LIQUIDITY_FREE",
            "engine_version": ENGINE_VERSION,
            "bars": sc_data["bars"],
            "levels": sc_data["levels"],
            "selected_setup": {"setup_id": "st_rej_exec", "setup_type": "LIQUIDITY_REJECTION", "wick_ratio": 0.68, "sweep_bar_time": t_active, "mss_bar_time": t_active + 120},
            "selected_trade": rep_json["trades"][0],
            "annotation_audit": {},
        },
        "M15",
    )
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"

    _, zip_raw = build_visual_audit_zip(wh, store, "bt_v12_test")
    with zipfile.ZipFile(io.BytesIO(zip_raw)) as zf:
        stats = json.loads(zf.read("resumen_estadistico.json").decode("utf-8"))
        assert stats["extended_breakdowns"]["by_setup_type"]["LIQUIDITY_REJECTION"]["closed_count"] == 1
