"""Pruebas de regresión específicas NanoLiquidity V1.3.1 — Corrección técnica y causal SMC."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from nanoliquidity.backtest import BacktestRunConfig, BacktestRunner, BacktestStore, load_backtest_report
from nanoliquidity.clock import VirtualClock
from nanoliquidity.config import load_config, save_config_atomic
from nanoliquidity.db import Database
from nanoliquidity.engine import NanoLiquidityEngine
from nanoliquidity.execution import ExecutionManager
from nanoliquidity.history_downloader import HistoryWarehouse, _compute_joint_window
from nanoliquidity.models import (
    Bar,
    LevelStatus,
    LiquidityLevel,
    ModalityId,
    QuoteTick,
    RejectionCode,
    SetupState,
    Side,
    ZoneStatus,
)
from nanoliquidity.risk import RiskBudgetManager, TradePlan
from nanoliquidity.smc_core import (
    analyze_smc_structure,
    detect_fvgs_in_bars,
    detect_opening_gaps_in_bars,
)
from nanoliquidity.strategy_smc import SMCStrategyEngine
from nanoliquidity.time_utils import TZ_NY, UTC
from nanoliquidity.virtual_broker import VirtualBrokerConfig, VirtualBrokerGateway
from tests.conftest import ROOT_DIR, default_nas_spec, default_xau_spec, make_bar
from tests.test_backtest_and_parity import _write_bars_to_warehouse
from tests.test_v13_smc import _build_m5_warmup, _make_trend_h1_bars, _smc_cfg


# ---------------------------------------------------------------------------
# 1. Error crítico: liquidez objetivo alcanzada antes del fill + carreras y ventanas
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("direction", ["BUY", "SELL"])
def test_v13_1_target_reached_before_fill_cancelled_same_minute_and_identical_ts(tmp_path, direction: str):
    """Caso reproducido BUY y simétrico SELL: TP alcanzado en tick previo cancela LIMIT antes del retroceso."""
    cfg_path, cfg = _smc_cfg(tmp_path, enabled_mods=[ModalityId.XAUUSD_SMC_CONTINUATION.value])
    cfg["operational_mode"] = "DEMO_ORDERS"
    save_config_atomic(cfg_path, cfg)

    spec_xau = default_xau_spec()
    spec_nas = default_nas_spec()
    t0 = int(datetime(2026, 11, 20, 14, 0, tzinfo=UTC).timestamp())
    horizon = t0 + 120

    # Caso A: ticks dentro del MISMO minuto M1 (t0+10s alcanza TP; t0+30s cruza precio limit)
    # Caso B: ticks con TIMESTAMP IDÉNTICO en milisegundos (t0+10.000s index 0 alcanza TP; index 1 cruza limit)
    for identical_ts in (False, True):
        ts_tp = (t0 + 10) * 1000
        ts_lim = ts_tp if identical_ts else (t0 + 30) * 1000
        if direction == "BUY":
            lim_px, sl_px, tp_px = 3005.0, 3000.0, 3020.0
            tick_rows = [
                (t0 * 1000, 3010.0, 3010.2),
                (ts_tp, 3021.0, 3021.2),     # Bid >= TP 3020.0
                (ts_lim, 3004.8, 3004.9),    # Ask <= LIMIT 3005.0 después del TP!
            ]
        else:
            lim_px, sl_px, tp_px = 3015.0, 3020.0, 3000.0
            tick_rows = [
                (t0 * 1000, 3010.0, 3010.2),
                (ts_tp, 2999.7, 2999.9),     # Ask <= TP 3000.0
                (ts_lim, 3015.1, 3015.3),    # Bid >= LIMIT 3015.0 después del TP!
            ]

        ticks_xau = {
            "time_msc": np.array([r[0] for r in tick_rows], dtype="int64"),
            "time_sec": np.array([r[0] // 1000 for r in tick_rows], dtype="int64"),
            "bid": np.array([r[1] for r in tick_rows], dtype="float64"),
            "ask": np.array([r[2] for r in tick_rows], dtype="float64"),
        }
        bars_map = {
            ("XAUUSD", "M1"): [make_bar("XAUUSD", "M1", t0 - 60, 3010.0, 3011.0, 3009.0, 3010.0), make_bar("XAUUSD", "M1", t0, 3010.0, 3021.5, 2999.5, 3010.0)],
            ("XAUUSD", "M5"): _build_m5_warmup("XAUUSD", t0 - 20 * 300, 20, 3010.0, 0.01),
            ("XAUUSD", "M15"): [make_bar("XAUUSD", "M15", t0 - i * 900, 3008.0, 3012.0, 3006.0, 3010.0) for i in range(10, 0, -1)],
            ("XAUUSD", "H1"): _make_trend_h1_bars("XAUUSD", t0 - 24 * 3600, direction, 24),
            ("NAS100", "M1"): [make_bar("NAS100", "M1", t0 - 60, 20000.0, 20005.0, 19995.0, 20000.0), make_bar("NAS100", "M1", t0, 20000.0, 20005.0, 19995.0, 20000.0)],
            ("NAS100", "M5"): _build_m5_warmup("NAS100", t0 - 20 * 300, 20, 20000.0, 0.1),
            ("NAS100", "M15"): [make_bar("NAS100", "M15", t0 - i * 900, 20000.0, 20010.0, 19990.0, 20000.0) for i in range(10, 0, -1)],
            ("NAS100", "H1"): _make_trend_h1_bars("NAS100", t0 - 24 * 3600, direction, 24),
        }

        clk = VirtualClock(t0)
        vb = VirtualBrokerGateway(clk, {"XAUUSD": spec_xau, "NAS100": spec_nas}, bars_map, {"XAUUSD": ticks_xau})
        vb.initialize()

        sub_dir = tmp_path / f"case_{direction}_{identical_ts}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        cfg_sub = copy.deepcopy(cfg)
        cfg_sub["db_path"] = str(sub_dir / "eng.sqlite3")
        cfg_sub_path = sub_dir / "cfg.json"
        save_config_atomic(cfg_sub_path, cfg_sub)

        eng = NanoLiquidityEngine(cfg_sub_path, gw=vb, demo_orders_authorized=True, clock=clk, cfg_override=cfg_sub)
        eng.startup(now_utc=t0)
        iso = datetime.fromtimestamp(t0 + 3600, tz=UTC).isoformat()
        with eng.db.transaction(immediate=True) as conn:
            conn.execute("INSERT OR REPLACE INTO news_health VALUES(1,'HIST','OK',?,?,?,?,0,'OK')", (iso, iso, t0 - 86400, t0 + 86400))
        eng.last_calendar_refresh_utc = t0 + 3600

        # Emitir orden pendiente limit utilizando el protocolo oficial ExecutionManager
        side_enum = Side.BUY if direction == "BUY" else Side.SELL
        plan = TradePlan(
            approved=True, reason="Test limit watch", symbol="XAUUSD", direction=side_enum,
            entry_price=lim_px, sl_price=sl_px, tp_price=tp_px, target_level=None,
            volume=0.05, risk_usd=25.0, reserved_risk_usd=25.0, gross_tp_usd=75.0, net_tp_usd=74.6,
            expected_rr=2.98, commission_usd=0.37, slippage_reserve_usd=0.0, estimated_swap_usd=0.0,
            spread_ticks=20.0, margin_required_usd=100.0, swap_is_estimate=False, tp_method="STRUCTURAL_SMC",
        )
        ok_pl, msg_pl, tk = eng.execution.place_pending_limit_order(
            modality=ModalityId.XAUUSD_SMC_CONTINUATION.value,
            setup_id=f"SETUP_WATCH_{direction}_{identical_ts}",
            plan=plan, spec=spec_xau, expiry_utc=t0 + 3600, session_name="LONDRES",
            entry_reason="TP before fill test", context_snapshot={"limit_emitted_utc": t0},
            equity_usd=10000.0, now_utc=t0,
        )
        assert ok_pl and tk is not None

        # Ciclo común planificador -> broker -> motor idéntico al de BacktestRunner
        while True:
            watches = eng.get_active_limit_watches()
            if not watches:
                break
            nxt = vb.next_price_watch_utc(watches, horizon)
            if nxt is None:
                break
            clk.set_time(nxt)
            vb.advance_to(nxt)
            eng.run_once(int(nxt))

        # Avanzar más allá del tick limit para confirmar que la orden cancelada ya NO se ejecuta
        clk.set_time(horizon)
        vb.advance_to(horizon)
        eng.run_once(horizon)

        assert len(vb.positions_get()) == 0
        assert len(vb.orders_get()) == 0
        assert not [d for d in vb.deals if d.entry == 0]
        ord_row = eng.db.query_one("SELECT state, cancel_reason FROM orders WHERE order_ticket=?", (tk,))
        assert ord_row["state"] == "CANCELLED"
        assert "Objetivo estructural TP alcanzado" in ord_row["cancel_reason"]
        # Reserva de riesgo liberada
        assert eng.budget_mgr.get_budget_snapshot(horizon).open_reserved_risk_usd == pytest.approx(0.0)
        eng.shutdown()


def test_v13_1_cancel_race_with_latency_expiry_news_and_window_end(tmp_path):
    """Verifica carrera cancelación vs fill bajo latencia, expiración estricta, noticias y cierre ventana NAS100."""
    cfg_path, cfg = _smc_cfg(tmp_path, enabled_mods=[ModalityId.NAS100_SMC_CONTINUATION.value])
    cfg["operational_mode"] = "DEMO_ORDERS"
    save_config_atomic(cfg_path, cfg)

    spec_nas = default_nas_spec()
    spec_xau = default_xau_spec()

    # 1) Carrera de latencia (latency_ms=500): cancelación enviada a t0 llega a t0+500ms;
    #    tick fill llega a t0+200ms -> fill gana la carrera y ExecutionManager conserva la posición FILLED (no marca CANCELLED!).
    t0 = int(datetime(2026, 11, 20, 10, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    ticks_race = {
        "time_msc": np.array([t0 * 1000, t0 * 1000 + 200], dtype="int64"),
        "time_sec": np.array([t0, t0], dtype="int64"),
        "bid": np.array([20020.0, 19999.5], dtype="float64"),
        "ask": np.array([20020.5, 20000.0], dtype="float64"),  # t0+200ms llena BUY LIMIT @ 20000
    }
    clk1 = VirtualClock(t0)
    vb1 = VirtualBrokerGateway(clk1, {"NAS100": spec_nas}, {("NAS100", "M1"): []}, {"NAS100": ticks_race}, vb_cfg=VirtualBrokerConfig(latency_ms=500))
    vb1.initialize()
    db1 = Database(tmp_path / "race.sqlite3")
    rbm1 = RiskBudgetManager(db1, cfg, clk1)
    ex1 = ExecutionManager(vb1, db1, cfg, rbm1, clk1)
    plan_nas = TradePlan(
        approved=True, reason="Race", symbol="NAS100", direction=Side.BUY,
        entry_price=20000.0, sl_price=19980.0, tp_price=20060.0, target_level=None,
        volume=0.5, risk_usd=25.0, reserved_risk_usd=25.0, gross_tp_usd=75.0, net_tp_usd=75.0,
        expected_rr=3.0, commission_usd=0.0, slippage_reserve_usd=0.0, estimated_swap_usd=0.0,
        spread_ticks=5.0, margin_required_usd=100.0, swap_is_estimate=False, tp_method="STRUCTURAL_SMC",
    )
    ok_r, _, tk_r = ex1.place_pending_limit_order(
        modality=ModalityId.NAS100_SMC_CONTINUATION.value, setup_id="RACE1", plan=plan_nas,
        spec=spec_nas, expiry_utc=t0 + 3600, session_name="NY", entry_reason="Race",
        context_snapshot={"limit_emitted_utc": t0}, equity_usd=10000.0, now_utc=t0,
    )
    assert ok_r and tk_r is not None
    # Llega el tick después de arrival de la orden limit? Con latency=500, la orden llega a t0+500ms; avancemos orden ya activa:
    clk1.set_time(t0 + 1.0)
    vb1.advance_to(t0 + 1.0)
    # Nueva orden cuando reloj ya es t0+1.0 (llegará a t0+1.5), ponemos cancelación después de activa
    ticks_race2 = {
        "time_msc": np.array([(t0 + 1) * 1000, (t0 + 2) * 1000, (t0 + 2) * 1000 + 200], dtype="int64"),
        "time_sec": np.array([t0 + 1, t0 + 2, t0 + 2], dtype="int64"),
        "bid": np.array([20020.0, 20020.0, 19999.5], dtype="float64"),
        "ask": np.array([20020.5, 20020.5, 20000.0], dtype="float64"),
    }
    clk_r2 = VirtualClock(t0 + 1)
    vb_r2 = VirtualBrokerGateway(clk_r2, {"NAS100": spec_nas}, {("NAS100", "M1"): []}, {"NAS100": ticks_race2}, vb_cfg=VirtualBrokerConfig(latency_ms=500))
    vb_r2.initialize()
    db_r2 = Database(tmp_path / "race2.sqlite3")
    rbm_r2 = RiskBudgetManager(db_r2, cfg, clk_r2)
    ex_r2 = ExecutionManager(vb_r2, db_r2, cfg, rbm_r2, clk_r2)
    _, _, tk2 = ex_r2.place_pending_limit_order(
        modality=ModalityId.NAS100_SMC_CONTINUATION.value, setup_id="RACE2", plan=plan_nas,
        spec=spec_nas, expiry_utc=t0 + 3600, session_name="NY", entry_reason="Race2",
        context_snapshot={"limit_emitted_utc": t0 + 1}, equity_usd=10000.0, now_utc=t0 + 1,
    )
    clk_r2.set_time(t0 + 2.0)
    vb_r2.advance_to(t0 + 2.0)  # Orden limit ya activa en t0+1.5
    # En t0+2.0 enviamos cancelación (arrival t0+2.5), pero a t0+2.2 llega el fill!
    cancelled_now = ex_r2.cancel_pending_limit_order(tk2, "TP alcanzado", t0 + 2)
    assert cancelled_now is False  # 10008 pendiente de confirmación
    clk_r2.set_time(t0 + 3.0)
    vb_r2.advance_to(t0 + 3.0)
    assert len(vb_r2.positions_get()) == 1  # El fill de t0+2.2 ganó la carrera antes de t0+2.5
    assert ex_r2.cancel_pending_limit_order(tk2, "Intento tarde", t0 + 3) is False  # NO marca CANCELLED una posición viva!
    ex_r2.reconcile_with_mt5(t0 + 3)
    assert db_r2.query_one("SELECT state FROM orders WHERE order_ticket=?", (tk2,))["state"] == "FILLED"

    # 2) Expiración estricta en tick exactamente en exp_msc -> expira sin llenarse
    t_exp = t0 + 60
    ticks_exp = {
        "time_msc": np.array([t0 * 1000, t_exp * 1000], dtype="int64"),
        "time_sec": np.array([t0, t_exp], dtype="int64"),
        "bid": np.array([20020.0, 19999.0], dtype="float64"),
        "ask": np.array([20020.5, 19999.5], dtype="float64"),  # Tick justo en t_exp NO debe llenar
    }
    clk_e = VirtualClock(t0)
    vb_e = VirtualBrokerGateway(clk_e, {"NAS100": spec_nas}, {("NAS100", "M1"): []}, {"NAS100": ticks_exp})
    vb_e.initialize()
    r_lim = vb_e.order_send({"action": 5, "symbol": "NAS100", "volume": 0.5, "type": 2, "price": 20000.0, "sl": 19980.0, "tp": 20060.0, "magic": 26130104, "type_time": 1, "expiration": t_exp})
    lo_e = vb_e.orders_get()[0]
    clk_e.set_time(t_exp)
    vb_e.advance_to(t_exp)
    assert len(vb_e.positions_get()) == 0
    assert lo_e.state == "EXPIRED"

    # 3) Orden pendiente NAS100 al finalizar ventana operativa 16:00 NY se cancela; si había noticia también se cancela
    t_pre = int(datetime(2026, 11, 20, 15, 59, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    t_1600 = int(datetime(2026, 11, 20, 16, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    bars_win = {
        ("NAS100", "M1"): [make_bar("NAS100", "M1", t_pre - 60, 20020.0, 20022.0, 20018.0, 20020.0), make_bar("NAS100", "M1", t_pre, 20020.0, 20022.0, 20018.0, 20020.0)],
        ("NAS100", "M5"): _build_m5_warmup("NAS100", t_pre - 20 * 300, 20, 20020.0, 0.1),
        ("NAS100", "M15"): [make_bar("NAS100", "M15", t_pre - i * 900, 20020.0, 20025.0, 20015.0, 20020.0) for i in range(10, 0, -1)],
        ("NAS100", "H1"): _make_trend_h1_bars("NAS100", t_pre - 24 * 3600, "BUY", 24),
        ("XAUUSD", "M1"): [make_bar("XAUUSD", "M1", t_pre - 60, 3000.0, 3001.0, 2999.0, 3000.0)],
        ("XAUUSD", "M5"): _build_m5_warmup("XAUUSD", t_pre - 20 * 300, 20, 3000.0, 0.01),
        ("XAUUSD", "M15"): [make_bar("XAUUSD", "M15", t_pre - i * 900, 3000.0, 3002.0, 2998.0, 3000.0) for i in range(10, 0, -1)],
        ("XAUUSD", "H1"): _make_trend_h1_bars("XAUUSD", t_pre - 24 * 3600, "BUY", 24),
    }
    clk_w = VirtualClock(t_pre)
    vb_w = VirtualBrokerGateway(clk_w, {"NAS100": spec_nas, "XAUUSD": spec_xau}, bars_win, {})
    vb_w.initialize()
    sub_w = tmp_path / "win_cancel"
    sub_w.mkdir(parents=True, exist_ok=True)
    cfg_w = copy.deepcopy(cfg)
    cfg_w["db_path"] = str(sub_w / "win.sqlite3")
    cfg_w_p = sub_w / "cfg.json"
    save_config_atomic(cfg_w_p, cfg_w)
    eng_w = NanoLiquidityEngine(cfg_w_p, gw=vb_w, demo_orders_authorized=True, clock=clk_w, cfg_override=cfg_w)
    eng_w.startup(now_utc=t_pre)
    iso_w = datetime.fromtimestamp(t_pre + 7200, tz=UTC).isoformat()
    with eng_w.db.transaction(immediate=True) as conn:
        conn.execute("INSERT OR REPLACE INTO news_health VALUES(1,'HIST','OK',?,?,?,?,0,'OK')", (iso_w, iso_w, t_pre - 86400, t_pre + 86400))
    eng_w.last_calendar_refresh_utc = t_pre + 7200
    eng_w.run_once(now_utc=t_pre)
    _, _, tk_w = eng_w.execution.place_pending_limit_order(
        modality=ModalityId.NAS100_SMC_CONTINUATION.value, setup_id="WIN_NAS_LIM", plan=plan_nas,
        spec=spec_nas, expiry_utc=t_pre + 3600, session_name="NY", entry_reason="Win",
        context_snapshot={"limit_emitted_utc": t_pre}, equity_usd=10000.0, now_utc=t_pre,
    )
    clk_w.set_time(t_1600)
    vb_w.advance_to(t_1600)
    eng_w.run_once(now_utc=t_1600)
    assert vb_w.orders_get() == []
    assert eng_w.db.query_one("SELECT state FROM orders WHERE order_ticket=?", (tk_w,))["state"] == "CANCELLED"
    eng_w.shutdown()


# ---------------------------------------------------------------------------
# 2. Error crítico: SL ignorado en la vela del fill OHLC, Ask SELL, ambigüedad, gaps, latencia y MFE/MAE
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("direction", ["BUY", "SELL"])
def test_v13_1_ohlc_same_bar_sl_tp_ambiguity_gap_spread_latency_and_excursions(direction: str):
    """Cubre exhaustivamente todos los casos OHLC M1 BUY/SELL, Ask spread, latencia y excursión post-fill."""
    spec = default_xau_spec()
    t0 = int(datetime(2026, 11, 20, 14, 0, tzinfo=UTC).timestamp())
    is_buy = direction == "BUY"

    def _run_bar_case(bars_seq: list[Bar], lim: float, sl: float, tp: float, lat_ms: int = 0, step_to: int | None = None):
        clk = VirtualClock(t0)
        vb = VirtualBrokerGateway(clk, {"XAUUSD": spec}, {("XAUUSD", "M1"): bars_seq}, {}, vb_cfg=VirtualBrokerConfig(latency_ms=lat_ms))
        vb.initialize()
        otype = 2 if is_buy else 3
        res = vb.order_send({"action": 5, "symbol": "XAUUSD", "volume": 0.1, "type": otype, "price": lim, "sl": sl, "tp": tp, "magic": 26130101, "type_time": 1, "expiration": t0 + 3600})
        assert res.retcode in (10008, 10009)
        t_fin = step_to if step_to is not None else bars_seq[-1].close_time
        clk.set_time(t_fin)
        vb.advance_to(t_fin)
        return vb, res.order

    # A) Caso reproducido exacto: Fill y SL en la MISMA vela M1 (spread explícito 10 pts = 0.10)
    if is_buy:
        bars_sl = [
            make_bar("XAUUSD", "M1", t0 - 60, 3010.0, 3011.0, 3009.0, 3010.0),
            make_bar("XAUUSD", "M1", t0, 3010.0, 3011.0, 2998.0, 3006.0),     # dip a 2998 cruza 3005 y luego SL 3000!
            make_bar("XAUUSD", "M1", t0 + 60, 3006.0, 3021.0, 3006.0, 3020.0),  # vela siguiente NO debe dar TP fantasma
        ]
        vb_a, tk_a = _run_bar_case(bars_sl, 3005.0, 3000.0, 3020.0)
    else:
        bars_sl = [
            make_bar("XAUUSD", "M1", t0 - 60, 3010.0, 3011.0, 3009.0, 3010.0),
            make_bar("XAUUSD", "M1", t0, 3010.0, 3022.0, 3009.0, 3014.0),     # spike a 3022 cruza 3015 y SL 3020!
            make_bar("XAUUSD", "M1", t0 + 60, 3014.0, 3014.0, 2999.0, 3000.0),
        ]
        vb_a, tk_a = _run_bar_case(bars_sl, 3015.0, 3020.0, 3000.0)
    assert len(vb_a.positions_get()) == 0
    out_a = [d for d in vb_a.deals if d.entry == 1][0]
    assert out_a.reason == 4  # SL durante la vela del fill!
    assert out_a.time_msc == (t0 + 60) * 1000
    assert vb_a.position_certification[tk_a] == "UNVERIFIABLE"
    assert vb_a.closed_excursions[tk_a]["coverage"] == "ESTIMADA_OHLC_M1"

    # B) Fill y TP potencialmente ambiguos en misma vela (cierre NO llega al TP -> NO asumir TP!)
    if is_buy:
        bars_amb_tp = [
            make_bar("XAUUSD", "M1", t0 - 60, 3008.0, 3009.0, 3007.0, 3008.0),
            make_bar("XAUUSD", "M1", t0, 3008.0, 3021.0, 3004.0, 3006.0),  # toca 3005 y high=3021, pero close=3006 < 3020
        ]
        vb_b, tk_b = _run_bar_case(bars_amb_tp, 3005.0, 3000.0, 3020.0)
    else:
        bars_amb_tp = [
            make_bar("XAUUSD", "M1", t0 - 60, 3012.0, 3013.0, 3011.0, 3012.0),
            make_bar("XAUUSD", "M1", t0, 3012.0, 3016.0, 2999.0, 3014.0),  # toca 3015 y low=2999, close=3014 > 3000
        ]
        vb_b, tk_b = _run_bar_case(bars_amb_tp, 3015.0, 3020.0, 3000.0)
    assert len(vb_b.positions_get()) == 1  # Conservador: NO asume TP ocurrido después del fill!
    assert vb_b.position_certification[tk_b] == "UNVERIFIABLE"
    assert any(n["type"] == "AMBIGUOUS_FILL_TP_SAME_BAR_OHLC" for n in vb_b.execution_notes)
    # Excursión MFE NO debe incorporar el extremo pre-fill (3021 BUY / 2999 SELL)
    exc_b = vb_b.get_position_excursion(tk_b)
    if is_buy:
        assert exc_b["mfe_price"] < 3010.0
    else:
        assert exc_b["mfe_price"] > 3010.0

    # C) Fill, SL y TP todos dentro de la misma vela -> gana SL y registra ambigüedad explícita
    bars_all3 = [
        make_bar("XAUUSD", "M1", t0 - 60, 3008.0 if is_buy else 3012.0, 3009.0 if is_buy else 3013.0, 3007.0 if is_buy else 3011.0, 3008.0 if is_buy else 3012.0),
        make_bar("XAUUSD", "M1", t0, 3008.0 if is_buy else 3012.0, 3025.0, 2998.0, 3012.0),
    ]
    vb_c, tk_c = _run_bar_case(bars_all3, 3005.0 if is_buy else 3015.0, 3000.0 if is_buy else 3020.0, 3020.0 if is_buy else 3000.0)
    assert len(vb_c.positions_get()) == 0
    assert [d for d in vb_c.deals if d.entry == 1][0].reason == 4
    assert any(n["type"] == "AMBIGUOUS_FILL_SL_TP_SAME_BAR_OHLC" for n in vb_c.execution_notes)

    # D) Gap de apertura cruzando Limit y Gap atravesando SL
    b_gap_pre = make_bar("XAUUSD", "M1", t0 - 60, 3010.0, 3011.0, 3009.0, 3010.0)
    b_gap_cur = make_bar("XAUUSD", "M1", t0, 3010.0, 3011.0, 3009.0, 3010.0)
    b_gap_open = Bar("XAUUSD", "M1", t0 + 60, t0 + 120, 3003.0 if is_buy else 3017.0, 3004.0 if is_buy else 3018.0, 3002.5 if is_buy else 3016.5, 3003.5 if is_buy else 3017.5, 100, spread=10)
    b_gap_sl = Bar("XAUUSD", "M1", t0 + 120, t0 + 180, 2997.0 if is_buy else 3023.0, 2998.0 if is_buy else 3024.0, 2996.5 if is_buy else 3022.5, 2997.5 if is_buy else 3023.5, 100, spread=10)
    vb_d, _ = _run_bar_case([b_gap_pre, b_gap_cur, b_gap_open, b_gap_sl], 3005.0 if is_buy else 3015.0, 3000.0 if is_buy else 3020.0, 3020.0 if is_buy else 3000.0)
    in_d = [d for d in vb_d.deals if d.entry == 0][0]
    out_d = [d for d in vb_d.deals if d.entry == 1][0]
    assert (in_d.price <= 3003.2) if is_buy else (in_d.price >= 3016.9)
    assert out_d.reason == 4 and ((out_d.price <= 2997.1) if is_buy else (out_d.price >= 3023.0))

    # E) Reconstrucción Ask por spread para posición SELL (High_Bid=3019.90 + spread=0.30 -> Ask=3020.20 >= SL 3020.0!)
    if not is_buy:
        bars_sp = [
            make_bar("XAUUSD", "M1", t0 - 60, 3010.0, 3011.0, 3009.0, 3010.0),
            Bar("XAUUSD", "M1", t0, t0 + 60, 3014.0, 3016.2, 3013.5, 3015.5, 100, spread=30),         # llena SELL LIMIT 3015
            Bar("XAUUSD", "M1", t0 + 60, t0 + 120, 3015.5, 3019.9, 3015.0, 3018.0, 100, spread=30),   # High_Bid=3019.9 < 3020 pero High_Ask=3020.2 >= SL 3020!
        ]
        vb_sp, _ = _run_bar_case(bars_sp, 3015.0, 3020.0, 3000.0)
        assert len(vb_sp.positions_get()) == 0
        assert [d for d in vb_sp.deals if d.entry == 1][0].reason == 4

    # F) Fill posterior a latencia con ticks reales (tick previo al arribo NO llena; posterior SÍ llena y no hereda MFE/MAE previo)
    t_pre = t0 * 1000 + 200
    t_arr = t0 * 1000 + 500
    t_post = t0 * 1000 + 600
    t_after = t0 * 1000 + 900
    ticks_lat = {
        "time_msc": np.array([t0 * 1000, t_pre, t_post, t_after], dtype="int64"),
        "time_sec": np.array([t0, t0, t0, t0], dtype="int64"),
        "bid": np.array([3010.0, 3004.5 if is_buy else 3015.5, 3004.7 if is_buy else 3015.2, 3007.0 if is_buy else 3013.0], dtype="float64"),
        "ask": np.array([3010.2, 3004.7 if is_buy else 3015.7, 3004.9 if is_buy else 3015.4, 3007.2 if is_buy else 3013.2], dtype="float64"),
    }
    clk_l = VirtualClock(t0)
    vb_l = VirtualBrokerGateway(clk_l, {"XAUUSD": spec}, {("XAUUSD", "M1"): []}, {"XAUUSD": ticks_lat}, vb_cfg=VirtualBrokerConfig(latency_ms=500))
    vb_l.initialize()
    res_l = vb_l.order_send({"action": 5, "symbol": "XAUUSD", "volume": 0.1, "type": 2 if is_buy else 3, "price": 3005.0 if is_buy else 3015.0, "sl": 3000.0 if is_buy else 3020.0, "tp": 3020.0 if is_buy else 3000.0, "magic": 26130101, "type_time": 1, "expiration": t0 + 600})
    clk_l.set_time(t_arr / 1000.0 - 0.1)
    vb_l.advance_to(t_arr / 1000.0 - 0.1)
    assert len(vb_l.positions_get()) == 0  # Tick de t_pre (200ms) ocurrió antes del arribo (500ms) -> NO llena
    clk_l.set_time(t_after / 1000.0)
    vb_l.advance_to(t_after / 1000.0)
    pos_l = vb_l.positions_get()[0]
    assert pos_l.fill_time_msc == t_post
    exc_l = vb_l.get_position_excursion(res_l.order)
    assert exc_l["coverage"] == "VERIFICADA_TICK"
    # MAE no pudo incluir el tick pre-arribo 3004.5/3015.5
    assert (exc_l["mae_price"] >= 3004.7) if is_buy else (exc_l["mae_price"] <= 3015.4)


# ---------------------------------------------------------------------------
# 3. Error crítico: FVG requiere velas consecutivas + registro separado de gaps
# ---------------------------------------------------------------------------
def test_v13_1_fvg_non_consecutive_bars_rejected_and_opening_gaps_recorded():
    t_base = int(datetime(2026, 11, 20, 14, 0, tzinfo=UTC).timestamp())
    # Caso exacto reproducido: 14:00, 14:05 y salto directo a 15:00 -> NO debe generar FVG!
    bars_gap = [
        make_bar("XAUUSD", "M5", t_base, 3000.0, 3001.0, 2999.5, 3000.8),             # 14:00
        make_bar("XAUUSD", "M5", t_base + 300, 3000.8, 3004.5, 3000.5, 3004.0),       # 14:05
        make_bar("XAUUSD", "M5", t_base + 3600, 3005.5, 3008.0, 3005.0, 3007.5),      # 15:00 (salto 50 min!)
    ]
    assert detect_fvgs_in_bars(bars_gap, "XAUUSD", "M5", t_base + 4200, tick_size=0.01) == []

    # Gap de fin de semana tampoco debe crear FVG
    fri = int(datetime(2026, 11, 20, 16, 50, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    sun = int(datetime(2026, 11, 22, 18, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    bars_wknd = [
        make_bar("XAUUSD", "M5", fri, 3000.0, 3001.0, 2999.5, 3000.8),
        make_bar("XAUUSD", "M5", fri + 300, 3000.8, 3004.0, 3000.5, 3003.5),
        make_bar("XAUUSD", "M5", sun, 3006.0, 3009.0, 3005.0, 3008.0),
    ]
    assert detect_fvgs_in_bars(bars_wknd, "XAUUSD", "M5", sun + 600, tick_size=0.01) == []

    # Los gaps de apertura sí se registran separadamente
    ogaps = detect_opening_gaps_in_bars(bars_gap, "XAUUSD", "M5", t_base + 4200, tick_size=0.01)
    assert len(ogaps) == 1
    assert ogaps[0].prev_close_utc == t_base + 600
    assert ogaps[0].curr_open_utc == t_base + 3600
    assert ogaps[0].gap_low == 3004.0 and ogaps[0].gap_high == 3005.5


# ---------------------------------------------------------------------------
# 4. Fidelidad estratégica SMC: MSS real vs BOS, FVG ligado al impulso, OB obligatorio y cronología HTF
# ---------------------------------------------------------------------------
def test_v13_1_smc_fidelity_mss_vs_bos_causal_fvg_mandatory_ob_and_chronological_batch(tmp_path):
    t0 = int(datetime(2026, 11, 19, 10, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    warmup = _build_m5_warmup("XAUUSD", t0 - 20 * 300, 14, 3000.0, 0.01)
    lt = warmup[-1].open_time

    # A) SMC Reversal NO debe aceptar BOS de continuación como MSS aunque cumpla >= 1 ATR
    _, cfg_rev = _smc_cfg(tmp_path, enabled_mods=[ModalityId.XAUUSD_SMC_REVERSAL.value])
    h1_bull = _make_trend_h1_bars("XAUUSD", t0 - 30 * 3600, "BUY", 24)
    # Secuencia alcista previa + barrido de un nivel LOW y luego un BOS alcista (NO hubo trend BEARISH previo -> es BOS, no MSS!)
    seq_bos_not_mss = [
        (3000.0, 3001.5, 2999.8, 3001.2),  # rompe warmup SH 3001.0 -> trend BULLISH
        (3001.2, 3002.0, 3000.8, 3001.8),  # SH 3002.0
        (3001.8, 3001.9, 2998.0, 3001.0),  # barrido debajo 2999.0 y recup (NO rompe SL por cierre, trend sigue BULLISH)
        (3001.0, 3001.4, 3000.5, 3001.2),  # confirma SH 3002.0
        (3001.2, 3007.5, 3001.0, 3007.0),  # rompe SH 3002.0 con > 1 ATR -> es BOS BUY (NO MSS!)
        (3007.0, 3009.0, 3004.0, 3008.5),  # cierra FVG [3001.4, 3004.0]
    ]
    bars_bos = warmup + [make_bar("XAUUSD", "M5", lt + (i + 1) * 300, *ohlc) for i, ohlc in enumerate(seq_bos_not_mss)]
    lvl_sw = LiquidityLevel(
        level_id="EXT:LOW", symbol="XAUUSD", level_type="PDL", direction_side="LOW",
        price=2999.0, formed_at_utc=t0 - 10000, available_from_utc=t0 - 10000,
        origin_session="DAILY", operational_date="2026-11-18", status=LevelStatus.AVAILABLE,
        category="DAILY", liquidity_scope="EXTERNAL", expires_at_utc=t0 + 86400,
    )
    clk_rev = VirtualClock(bars_bos[0].close_time)
    eng_rev = SMCStrategyEngine(cfg_rev, clk_rev)
    sigs_bos = []
    for k in range(13, len(bars_bos)):
        bk = bars_bos[k]
        clk_rev.set_time(bk.close_time)
        s_k, _, _ = eng_rev.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=bars_bos[: k + 1], m15_bars=[], h1_bars=h1_bull, h4_bars=None, levels=[lvl_sw], tick_size=0.01, now_utc=bk.close_time)
        sigs_bos.extend(s_k)
    assert sigs_bos == []  # BOS de continuación NO disparó Reversal

    # B) SMC Continuation sin Order Block válido NO debe emitirse como setup BOS+OB+FVG
    _, cfg_cont = _smc_cfg(tmp_path, enabled_mods=[ModalityId.XAUUSD_SMC_CONTINUATION.value])
    # Construimos barras sin ninguna vela bajista en las 4 velas previas al BOS alcista
    all_bull_seq = [
        (3000.0, 3000.5, 2999.8, 3000.4),  # SL
        (3000.4, 3001.8, 3000.3, 3001.5),  # SH
        (3001.5, 3001.6, 3001.4, 3001.55), # alcista (close >= open)
        (3001.55, 3001.7, 3001.4, 3001.65),# alcista
        (3001.65, 3001.75, 3001.5, 3001.7),# alcista
        (3001.7, 3001.78, 3001.6, 3001.75),# alcista (sin vela bajista previa!)
        (3001.75, 3008.0, 3001.7, 3007.5), # BOS BUY fuerte sin OB
        (3007.5, 3009.5, 3004.5, 3009.0),  # FVG BUY
    ]
    bars_no_ob = _build_m5_warmup("XAUUSD", t0 - 20 * 300, 14, 3000.0, 0.01)
    # Asegurar que las últimas 4 del warmup no interfieran ni tengan vela bajista
    bars_no_ob = [make_bar("XAUUSD", "M5", bars_no_ob[i].open_time, 3000.0 + i * 0.05, 3000.2 + i * 0.05, 2999.9 + i * 0.05, 3000.04 + i * 0.05) for i in range(14)]
    lt2 = bars_no_ob[-1].open_time
    bars_no_ob += [make_bar("XAUUSD", "M5", lt2 + (i + 1) * 300, *ohlc) for i, ohlc in enumerate(all_bull_seq)]
    clk_no = VirtualClock(bars_no_ob[0].close_time)
    eng_no = SMCStrategyEngine(cfg_cont, clk_no)
    sigs_no, trs_no = [], []
    for k in range(13, len(bars_no_ob)):
        bk = bars_no_ob[k]
        clk_no.set_time(bk.close_time)
        sk, tk_l, _ = eng_no.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=bars_no_ob[: k + 1], m15_bars=[], h1_bars=h1_bull, h4_bars=None, levels=[], tick_size=0.01, now_utc=bk.close_time)
        sigs_no.extend(sk)
        trs_no.extend(tk_l)
    assert sigs_no == []
    assert any(t.to_state == SetupState.SETUP_INVALIDATED.value and t.rejection_code == RejectionCode.NO_VALID_SMC_ZONE.value for t in trs_no)

    # C) _find_first_associated_fvg NO vincula un FVG posterior no relacionado con break_bar_open_utc
    bars_unrel = _build_m5_warmup("XAUUSD", t0 - 20 * 300, 14, 3000.0, 0.01)
    lt3 = bars_unrel[-1].open_time
    seq_unrel = [
        (3000.0, 3000.5, 2998.0, 2999.5),
        (2999.5, 3001.0, 2998.8, 3000.8),
        (3000.8, 3002.0, 3000.2, 3001.5),  # SH 3002.0
        (3001.5, 3001.6, 3000.5, 3000.8),
        (3000.8, 3001.2, 3000.3, 3000.6),
        (3000.6, 3000.9, 2999.5, 2999.9),  # OB BUY
        (2999.9, 3006.5, 2999.8, 3006.0),  # BOS BUY (NO deja FVG porque siguiente vela retrocede hasta 3000.5)
        (3006.0, 3006.5, 3000.5, 3005.0),  # solapa con high 3000.9 -> SIN FVG en el BOS!
        (3005.0, 3005.8, 3004.8, 3005.5),  # b1 de un FVG posterior no relacionado con break_bar!
        (3005.5, 3013.0, 3005.4, 3012.5),  # b2 posterior ajeno al BOS
        (3012.5, 3014.0, 3009.0, 3013.5),  # b3 cierra FVG [3005.8, 3009.0] no vinculado al break_bar
    ]
    bars_unrel += [make_bar("XAUUSD", "M5", lt3 + (i + 1) * 300, *ohlc) for i, ohlc in enumerate(seq_unrel)]
    clk_u = VirtualClock(bars_unrel[0].close_time)
    eng_u = SMCStrategyEngine(cfg_cont, clk_u)
    sigs_u = []
    for k in range(13, len(bars_unrel)):
        bk = bars_unrel[k]
        clk_u.set_time(bk.close_time)
        su, _, _ = eng_u.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=bars_unrel[: k + 1], m15_bars=[], h1_bars=h1_bull, h4_bars=None, levels=[], tick_size=0.01, now_utc=bk.close_time)
        sigs_u.extend(su)
    assert sigs_u == []  # FVG posterior desconectado del impulso BOS no debe disparar!

    # D) Procesamiento cronológico de tanda multi-barra M5 + bloqueo de señales vencidas tras reinicio/retraso
    bars_cont = _build_m5_warmup("XAUUSD", t0 - 20 * 300, 14, 3000.0, 0.01)
    lt4 = bars_cont[-1].open_time
    seq_ok = [
        (3000.0, 3000.5, 2998.0, 2999.5),
        (2999.5, 3001.0, 2998.8, 3000.8),
        (3000.8, 3002.0, 3000.2, 3001.5),
        (3001.5, 3001.6, 3000.5, 3000.8),
        (3000.8, 3001.2, 3000.3, 3000.6),
        (3000.6, 3000.9, 2999.5, 2999.9),  # OB BUY
        (2999.9, 3006.5, 2999.8, 3006.0),  # BOS BUY
        (3006.0, 3007.5, 3003.0, 3007.0),  # FVG BUY
    ]
    bars_ok = bars_cont + [make_bar("XAUUSD", "M5", lt4 + (i + 1) * 300, *ohlc) for i, ohlc in enumerate(seq_ok)]
    # En now_utc = bars_ok[-1].close_time + 5000s (más de 12 velas M5 después!) simulando reinicio tardío:
    t_late = bars_ok[-1].close_time + 5000
    clk_l = VirtualClock(bars_ok[-4].close_time)
    eng_l = SMCStrategyEngine(cfg_cont, clk_l)
    eng_l.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=bars_ok[:-3], m15_bars=[], h1_bars=h1_bull, h4_bars=None, levels=[], tick_size=0.01, now_utc=bars_ok[-4].close_time)
    clk_l.set_time(t_late)
    sigs_late, trs_late, _ = eng_l.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=bars_ok, m15_bars=[], h1_bars=h1_bull, h4_bars=None, levels=[], tick_size=0.01, now_utc=t_late)
    assert sigs_late == []  # Nunca emite órdenes ya vencidas tras retraso/reinicio!
    assert any(t.to_state == SetupState.SETUP_EXPIRED.value and t.rejection_code == RejectionCode.PENDING_ORDER_EXPIRED.value for t in trs_late)


# ---------------------------------------------------------------------------
# 5. Integridad histórica: distinción nominal vs efectivamente verificable
# ---------------------------------------------------------------------------
def test_v13_1_joint_window_distinguishes_nominal_vs_verifiable_with_discontinuities():
    t_s = int(datetime(2026, 11, 1, 0, 0, tzinfo=UTC).timestamp())
    t_e = int(datetime(2026, 11, 11, 0, 0, tzinfo=UTC).timestamp())  # 10 días

    items_ok = [
        {"asset": sym, "kind": tf, "earliest_utc": t_s, "latest_utc": t_e, "gap_count": 0, "status": "OK"}
        for sym in ("XAUUSD", "NAS100")
        for tf in ("H1", "M15", "M5", "M1")
    ]
    res_clean = _compute_joint_window(items_ok, require_ticks=False, gaps=[])
    assert res_clean["available"] is True
    assert res_clean["effectively_verifiable"] is True
    assert res_clean["verifiable_status"] == "VERIFICADA_CONTINUA"
    assert res_clean["internal_discontinuities_count"] == 0
    assert res_clean["largest_continuous_verifiable_segment"]["days"] == pytest.approx(10.0)

    # Ahora introducimos discontinuidad de 6h en el día 3 dentro de NAS100 M5 -> queda un tramo de 3 días y otro de ~6.75 días!
    items_gapped = [dict(it, gap_count=1, status="CON_HUECOS") if (it["asset"] == "NAS100" and it["kind"] == "M5") else it for it in items_ok]
    gaps = [{"asset": "NAS100", "kind": "M5", "gap_start_utc": t_s + 3 * 86400, "gap_end_utc": t_s + 3 * 86400 + 6 * 3600, "duration_sec": 6 * 3600, "reason": "Hueco MT5"}]
    res_gap = _compute_joint_window(items_gapped, require_ticks=False, gaps=gaps)
    assert res_gap["available"] is True
    assert res_gap["effectively_verifiable"] is False
    assert res_gap["verifiable_status"] == "NOMINAL_CON_DISCONTINUIDADES"
    assert res_gap["internal_discontinuities_count"] == 1
    assert res_gap["nominal_days"] == pytest.approx(10.0)
    assert res_gap["largest_continuous_verifiable_segment"]["days"] == pytest.approx(6.75)
    assert "discontinuidad" in res_gap["reason"].lower()
    assert res_gap["reason"] != "Cobertura conjunta verificada"
