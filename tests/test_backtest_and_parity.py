"""Pruebas unitarias e integrales del módulo de Backtesting con Motor Único y Paridad Demo."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from nanoliquidity.backtest import (
    BacktestRunConfig,
    BacktestRunner,
    BacktestStore,
    export_backtest_data,
    get_backtest_trade_chart,
)
from nanoliquidity.clock import RealClock, VirtualClock
from nanoliquidity.config import save_config_atomic
from nanoliquidity.engine import NanoLiquidityEngine
from nanoliquidity.history_downloader import HistoricalDownloader, HistoryWarehouse
from nanoliquidity.models import Bar, OperationalMode, QuoteTick
from nanoliquidity.mt5_gateway import AccountValidation, RealMT5Gateway
from nanoliquidity.parity import ParityRecorder, verify_trace_parity
from nanoliquidity.time_utils import TIMEFRAME_SECONDS, TZ_NY, UTC, utc_to_mt5_server_dt
from nanoliquidity.virtual_broker import VirtualBrokerConfig, VirtualBrokerGateway
from tests.conftest import default_nas_spec, default_xau_spec, make_bar


def _write_bars_to_warehouse(
    wh: HistoryWarehouse,
    symbol: str,
    tf: str,
    bars: list[Bar],
) -> None:
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    if not bars:
        return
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
            for b in bars
        ]
    )
    df["ym"] = pd.to_datetime(df["open_time"], unit="s", utc=True).dt.strftime("%Y-%m")
    folder = wh.bars_dir / symbol / tf
    folder.mkdir(parents=True, exist_ok=True)
    for ym, part in df.groupby("ym"):
        part = part.drop(columns=["ym"]).sort_values("open_time").reset_index(drop=True)
        pq.write_table(pa.Table.from_pandas(part, preserve_index=False), folder / f"{ym}.parquet", compression="snappy")


def _write_ticks_to_warehouse(
    wh: HistoryWarehouse,
    symbol: str,
    ticks: list[tuple[int, float, float]],
) -> None:
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    if not ticks:
        return
    df = pd.DataFrame(
        [
            {
                "time_msc": t_ms,
                "time_sec": t_ms // 1000,
                "bid": bid,
                "ask": ask,
                "flags": 0,
            }
            for t_ms, bid, ask in ticks
        ]
    )
    df["ym"] = pd.to_datetime(df["time_sec"], unit="s", utc=True).dt.strftime("%Y-%m")
    folder = wh.ticks_dir / symbol
    folder.mkdir(parents=True, exist_ok=True)
    for ym, part in df.groupby("ym"):
        part = part.drop(columns=["ym"]).sort_values("time_msc").reset_index(drop=True)
        pq.write_table(pa.Table.from_pandas(part, preserve_index=False), folder / f"{ym}.parquet", compression="snappy")


def _write_calendar_to_warehouse(wh: HistoryWarehouse, events: list[dict]) -> None:
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    if not events:
        return
    df = pd.DataFrame(events)
    df["ym"] = pd.to_datetime(df["event_utc"], unit="s", utc=True).dt.strftime("%Y-%m")
    wh.cal_dir.mkdir(parents=True, exist_ok=True)
    for ym, part in df.groupby("ym"):
        part = part.drop(columns=["ym"]).sort_values("event_utc").reset_index(drop=True)
        pq.write_table(pa.Table.from_pandas(part, preserve_index=False), wh.cal_dir / f"{ym}.parquet", compression="snappy")


def test_safety_forbids_backtest_with_real_mt5_or_real_clock(temp_env):
    _, cfg_path, cfg, gw = temp_env
    bad_cfg = copy.deepcopy(cfg)
    bad_cfg["operational_mode"] = OperationalMode.BACKTEST.value
    with pytest.raises(RuntimeError, match="SEGURIDAD"):
        NanoLiquidityEngine(cfg_path, gw=RealMT5Gateway(), clock=VirtualClock(1_700_000_000), cfg_override=bad_cfg)
    with pytest.raises(RuntimeError, match="SEGURIDAD"):
        NanoLiquidityEngine(cfg_path, gw=gw, clock=RealClock(), cfg_override=bad_cfg)


def test_virtual_broker_realism_spread_gap_latency_rollover_and_ohlc_ambiguity():
    t0 = int(datetime(2026, 12, 2, 16, 55, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    clock = VirtualClock(float(t0))
    specs = {"XAUUSD": default_xau_spec(), "NAS100": default_nas_spec()}

    # 1) Escenario con ticks reales: entrada BUY con latencia + slippage y gap bajista más allá del SL
    xau_m1 = [make_bar("XAUUSD", "M1", t0 - 60, 3700.0, 3701.0, 3699.5, 3700.0)]
    xau_ticks = {
        "time_msc": np.array(
            [
                t0 * 1000,               # cotización inicial 3700.00 / 3700.20
                (t0 + 1) * 1000,         # cotización al llegar latencia (1000ms): 3700.05 / 3700.25
                (t0 + 30) * 1000,        # gap por debajo del SL 3695.00 -> Bid salta directo a 3693.80
            ],
            dtype=np.int64,
        ),
        "bid": np.array([3700.00, 3700.05, 3693.80], dtype=np.float64),
        "ask": np.array([3700.20, 3700.25, 3694.10], dtype=np.float64),
    }
    vb = VirtualBrokerGateway(
        clock=clock,
        specs=specs,
        bars_by_sym_tf={("XAUUSD", "M1"): xau_m1, ("NAS100", "M1"): []},
        ticks_by_sym={"XAUUSD": xau_ticks},
        vb_cfg=VirtualBrokerConfig(
            initial_balance_usd=10000.0,
            latency_ms=1000,
            extra_slippage_ticks=2,
            commission_round_trip_per_lot={"XAUUSD": 7.34, "NAS100": 0.0},
        ),
    )

    res = vb.order_send(
        {
            "action": 1,
            "symbol": "XAUUSD",
            "volume": 0.10,
            "type": 0,  # BUY
            "price": 3700.20,
            "sl": 3695.00,
            "tp": 3725.00,
            "magic": 26120101,
            "comment": "test",
        }
    )
    # Con latencia=1000ms la orden queda en cola pendiente hasta broker_arrival_time (t0 + 1.0s)
    assert res.retcode == 10008 and res.pending is True
    assert len(vb.positions) == 0
    vb.advance_to(float(t0) + 0.5)
    assert len(vb.positions) == 0  # Aún no ha arribado al broker

    vb.advance_to(float(t0 + 1))
    assert len(vb.positions) == 1
    assert vb.positions[0].price_open == pytest.approx(3700.25 + 0.02, abs=1e-6)  # ask 3700.25 + 2 ticks slippage = 3700.27
    assert vb.position_certification[res.order] == "VERIFIED"

    # Avanzar atravesando rollover 17:00 NY miércoles (triple swap en XAUUSD) y el gap del SL
    clock.set_time(float(t0 + 360))
    vb.advance_to(float(t0 + 360))
    assert len(vb.positions) == 0
    close_deals = [d for d in vb.deals if d.entry == 1]
    assert len(close_deals) == 1
    # El SL era 3695.00, pero el gap cayó a Bid=3693.80 -> no regala fill perfecto en SL
    assert close_deals[0].price == pytest.approx(3693.80, abs=1e-6)
    assert close_deals[0].swap < 0  # Aplicó triple swap miércoles de rollover nocturno
    assert close_deals[0].commission == pytest.approx(-0.367, abs=1e-3)

    # 2) Escenario SIN ticks donde una barra OHLC contiene tanto SL como TP -> marca UNVERIFIABLE
    t2 = t0 + 1000
    clock2 = VirtualClock(float(t2))
    nas_m1 = [
        make_bar("NAS100", "M1", t2 - 60, 27000.0, 27005.0, 26995.0, 27000.0),
        make_bar("NAS100", "M1", t2, 27000.0, 27100.0, 26900.0, 27010.0),  # Ambigua: toca SL=26980 y TP=27080
    ]
    vb2 = VirtualBrokerGateway(
        clock=clock2,
        specs=specs,
        bars_by_sym_tf={("NAS100", "M1"): nas_m1},
        ticks_by_sym=None,
    )
    res2 = vb2.order_send(
        {
            "action": 1,
            "symbol": "NAS100",
            "volume": 0.5,
            "type": 0,
            "price": 27000.1,
            "sl": 26980.0,
            "tp": 27080.0,
            "magic": 26120103,
        }
    )
    assert res2.retcode == 10009
    assert vb2.position_certification[res2.order] == "UNVERIFIABLE"
    clock2.set_time(float(t2 + 60))
    vb2.advance_to(float(t2 + 60))
    assert any("OHLC_AMBIGUITY" in n["type"] for n in vb2.execution_notes)
    assert len(vb2.positions) == 0


def test_history_downloader_incremental_gaps_and_joint_period(temp_env):
    tmp_path, _, cfg, _ = temp_env
    wh = HistoryWarehouse(tmp_path / "hist")
    t_end = int(datetime(2026, 12, 4, 15, 0, tzinfo=UTC).timestamp())
    t_start = t_end - 6 * 86400

    class MockDownloadGW:
        def __init__(self) -> None:
            self.calls = 0

        def initialize(self) -> bool:
            return True

        def shutdown(self) -> None:
            pass

        def last_error(self):
            return (1, "OK")

        def validate_account(self, *a, **k):
            return AccountValidation(True, "Pepperstone-Demo:1", 1, "Pepperstone-Demo", "Pepperstone", "USD", 0, 2, 10000.0, 10000.0, 10000.0, True, True, True, True, False, "OK")

        def ensure_symbol(self, broker_symbol: str):
            return default_xau_spec() if broker_symbol == "XAUUSD" else default_nas_spec()

        def get_bars_range(self, symbol: str, broker_symbol: str, tf: str, start_utc: datetime, end_utc: datetime):
            self.calls += 1
            s_i = int(start_utc.timestamp())
            e_i = int(end_utc.timestamp())
            if e_i <= t_start:
                return []
            step = TIMEFRAME_SECONDS[tf]
            cur = max(s_i - (s_i % step), t_start - (t_start % step))
            out = []
            while cur <= min(e_i, t_end - step):
                # Introducir un hueco artificial intradía en NAS100 M5 para verificar detección de huecos
                if symbol == "NAS100" and tf == "M5" and cur == t_start + 3600 * 12:
                    cur += 1200  # salta 4 velas en mitad del día
                    continue
                out.append(make_bar(symbol, tf, cur, 3700.0, 3702.0, 3698.0, 3701.0))
                cur += step
            return out

        def copy_ticks_range(self, broker_symbol: str, start_dt: datetime, end_dt: datetime):
            s_ms = int(start_dt.timestamp()) * 1000
            e_ms = int(end_dt.timestamp()) * 1000
            limit_ms = (t_end - 2 * 86400) * 1000
            if e_ms <= limit_ms:
                return []
            start_real = max(s_ms, limit_ms)
            rows = []
            cur = start_real
            while cur < min(e_ms, t_end * 1000):
                rows.append((cur // 1000, 3700.0, 3700.2, 0.0, 0, cur, 0, 0.0))
                cur += 600_000
            return np.array(
                rows,
                dtype=[("time", "i8"), ("bid", "f8"), ("ask", "f8"), ("last", "f8"), ("volume", "u8"), ("time_msc", "i8"), ("flags", "u4"), ("volume_real", "f8")],
            )

    dl = HistoricalDownloader(wh, cfg, gw=MockDownloadGW())
    cov = dl.download_all(include_ticks=True, include_calendar=False)
    assert "XAUUSD" in cov.specs and "NAS100" in cov.specs
    assert cov.joint_m1_bar_period["available"] is True
    assert cov.joint_high_fidelity_period["available"] is False  # Sin calendario no certifica alta fidelidad completa
    assert any(g["asset"] == "NAS100" and g["kind"] == "M5" for g in cov.gaps)

    # Sembrar un mes de calendario para validar cálculo de ventana conjunta de alta fidelidad
    _write_calendar_to_warehouse(
        wh,
        [
            {
                "event_id": "ev1",
                "title": "US NFP",
                "currency": "USD",
                "impact": "High",
                "event_utc": t_end - 3600,
                "block_start_utc": t_end - 4500,
                "block_end_utc": t_end - 2700,
                "source": "RECORDED_TEST",
                "forecast": "180K",
                "previous": "175K",
            }
        ],
    )
    cov2 = wh.rebuild_coverage_and_integrity()
    assert cov2.joint_high_fidelity_period["available"] is True
    assert cov2.joint_high_fidelity_period["start_utc"] >= t_end - 3 * 86400


def _build_multi_day_gold_scenario(start_active_utc: int):
    """Construye barras históricas realistas con warmup (PDL=3700, H1 alcista) + setup ganador BUY después de start_active_utc."""
    bars: dict[tuple[str, str], list[Bar]] = {
        ("XAUUSD", "H1"): [],
        ("XAUUSD", "M15"): [],
        ("XAUUSD", "M5"): [],
        ("XAUUSD", "M1"): [],
        ("NAS100", "H1"): [],
        ("NAS100", "M15"): [],
        ("NAS100", "M5"): [],
        ("NAS100", "M1"): [],
    }
    warmup_start = start_active_utc - 3 * 86400
    end_utc = start_active_utc + 2 * 86400

    # H1 XAUUSD claramente ALCISTA antes y durante el período activo
    h1_seq = [
        (3690, 3695, 3688, 3692), (3692, 3696, 3690, 3694), (3694, 3698, 3680, 3685),  # SL1=3680
        (3685, 3705, 3684, 3703), (3703, 3715, 3700, 3712), (3712, 3720, 3710, 3716),  # SH1=3720
        (3716, 3718, 3695, 3698), (3698, 3702, 3690, 3696),                            # SL2=3690 > SL1
        (3696, 3715, 3695, 3712), (3712, 3728, 3710, 3725), (3725, 3735, 3722, 3732),  # SH2=3735 > SH1
    ]
    h1_t0 = warmup_start - 36 * 3600
    t = h1_t0
    idx = 0
    while t < end_utc:
        o, h, l, c = h1_seq[idx] if idx < len(h1_seq) else (3710.0, 3715.0, 3704.0, 3712.0)
        bars[("XAUUSD", "H1")].append(make_bar("XAUUSD", "H1", t, o, h, l, c))
        bars[("NAS100", "H1")].append(make_bar("NAS100", "H1", t, 27050.0, 27080.0, 27020.0, 27060.0))
        t += 3600
        idx += 1

    # M15
    t = warmup_start - 10 * 3600
    while t < end_utc:
        bars[("XAUUSD", "M15")].append(make_bar("XAUUSD", "M15", t, 3705.0, 3712.0, 3702.0, 3708.0))
        bars[("NAS100", "M15")].append(make_bar("NAS100", "M15", t, 27050.0, 27070.0, 27040.0, 27060.0))
        t += 900

    # Momento específico del setup: 10:00 NY del primer día activo (viernes/lunes hábil)
    active_ny = datetime.fromtimestamp(start_active_utc, tz=UTC).astimezone(TZ_NY)
    trig_day_ny = active_ny.date()
    sweep_open = int(datetime(trig_day_ny.year, trig_day_ny.month, trig_day_ny.day, 9, 45, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    mss_open = sweep_open + 300
    m1_trig_open = mss_open + 300

    # Día operativo previo con PDH=3760.0 / PDL=3700.0; luego oscila sin tocar 3760/3700 para preservar niveles AVAILABLE
    london_end = start_active_utc + 7 * 3600
    t = warmup_start
    ticks_xau: list[tuple[int, float, float]] = []
    while t < end_utc:
        if t < start_active_utc - 86400:
            bars[("XAUUSD", "M5")].append(make_bar("XAUUSD", "M5", t, 3715.0, 3760.0, 3700.0, 3710.0))
        elif t < start_active_utc:
            bars[("XAUUSD", "M5")].append(make_bar("XAUUSD", "M5", t, 3715.0, 3750.0, 3702.0, 3710.0))
        elif t < london_end:
            bars[("XAUUSD", "M5")].append(make_bar("XAUUSD", "M5", t, 3715.0, 3745.0, 3700.2, 3710.0))
        elif t < sweep_open - 6 * 300:
            bars[("XAUUSD", "M5")].append(make_bar("XAUUSD", "M5", t, 3715.0, 3735.0, 3700.3, 3710.0))
        elif t < sweep_open:
            bars[("XAUUSD", "M5")].append(make_bar("XAUUSD", "M5", t, 3701.5, 3703.5, 3700.2, 3700.5))
        elif t == sweep_open:
            bars[("XAUUSD", "M5")].append(make_bar("XAUUSD", "M5", t, 3700.5, 3701.5, 3698.5, 3700.9))  # Sweep PDL + reclaim M5
        elif t < sweep_open + 900:
            bars[("XAUUSD", "M5")].append(make_bar("XAUUSD", "M5", t, 3701.0, 3703.4, 3700.5, 3703.2))  # M1 pivot + ruptura sin tocar PDH
        elif t <= sweep_open + 3600:
            bars[("XAUUSD", "M5")].append(make_bar("XAUUSD", "M5", t, 3703.2, 3762.0, 3702.5, 3758.0))
        else:
            bars[("XAUUSD", "M5")].append(make_bar("XAUUSD", "M5", t, 3720.0, 3722.0, 3718.0, 3720.5))

        bars[("NAS100", "M5")].append(make_bar("NAS100", "M5", t, 27050.0, 27070.0, 27040.0, 27060.0))
        t += 300

    # Barras M1: tras sweep_open.close_time (reclaim), formar pivote M1 2+2 (SH=3702.5 en +2m, confirmado en +4m) y romper en +5m!
    t = warmup_start
    rec_done = sweep_open + 300
    m1_trig_open = rec_done + 5 * 60
    while t < end_utc:
        if t == rec_done:
            b = make_bar("XAUUSD", "M1", t, 3700.8, 3701.4, 3700.6, 3701.2)
        elif t == rec_done + 60:
            b = make_bar("XAUUSD", "M1", t, 3701.2, 3701.9, 3701.0, 3701.7)
        elif t == rec_done + 120:
            b = make_bar("XAUUSD", "M1", t, 3701.7, 3702.5, 3701.5, 3702.0)  # Centro Pivot High 2+2 = 3702.5
        elif t == rec_done + 180:
            b = make_bar("XAUUSD", "M1", t, 3702.0, 3702.2, 3701.2, 3701.4)
        elif t == rec_done + 240:
            b = make_bar("XAUUSD", "M1", t, 3701.4, 3701.9, 3701.1, 3701.7)  # Confirma Pivot 3702.5
        elif t == m1_trig_open:
            b = make_bar("XAUUSD", "M1", t, 3701.7, 3703.4, 3701.6, 3703.2)  # Ruptura confirmada M1!
        elif m1_trig_open < t <= m1_trig_open + 1200:
            b = make_bar("XAUUSD", "M1", t, 3703.2, 3755.0, 3703.0, 3752.0)  # Sube hacia TP fijo 4R (~3721)
        else:
            b = make_bar("XAUUSD", "M1", t, 3705.0, 3706.0, 3704.5, 3705.1)
        bars[("XAUUSD", "M1")].append(b)
        bars[("NAS100", "M1")].append(make_bar("NAS100", "M1", t, 27055.0, 27065.0, 27045.0, 27060.0))
        if t >= start_active_utc - 60:
            ticks_xau.append((b.close_time * 1000, b.close, round(b.close + 0.1, 2)))
            if m1_trig_open < t <= m1_trig_open + 600:
                ticks_xau.append(((b.open_time + 30) * 1000, 3725.0, 3725.2))
        t += 60

    return warmup_start, end_utc, sweep_open, m1_trig_open, bars, ticks_xau


def test_backtest_runner_warmup_isolation_zero_days_and_pause_resume(temp_env):
    tmp_path, cfg_path, cfg, _ = temp_env
    # Lunes 2026-12-07 00:00 NY -> activo 2 días hábiles + día extra sin datos
    start_active = int(datetime(2026, 12, 7, 0, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    warmup_start, end_utc, sweep_open, _, bars, ticks_xau = _build_multi_day_gold_scenario(start_active)

    wh = HistoryWarehouse(tmp_path / "warehouse")
    wh.save_spec_snapshot("XAUUSD", default_xau_spec(), {"commission_round_trip_per_lot": 7.34, "slippage_buffer_ticks": 1})
    wh.save_spec_snapshot("NAS100", default_nas_spec(), {"commission_round_trip_per_lot": 0.0, "slippage_buffer_ticks": 2})
    for (sym, tf), arr in bars.items():
        _write_bars_to_warehouse(wh, sym, tf, arr)
    _write_ticks_to_warehouse(wh, "XAUUSD", ticks_xau)
    _write_calendar_to_warehouse(
        wh,
        [
            {
                "event_id": "cal_ok",
                "title": "ISM Non-Manufacturing",
                "currency": "USD",
                "impact": "High",
                "event_utc": start_active + 3600,
                "block_start_utc": start_active + 2700,
                "block_end_utc": start_active + 4500,
                "source": "TEST_RECORDED",
                "forecast": "53",
                "previous": "52",
            }
        ],
    )

    store = BacktestStore(tmp_path / "backtests")
    runner = BacktestRunner(cfg_path, wh, store, root_dir=tmp_path)

    # Extender fin 1 día hábil más donde NO hay velas para comprobar clasificación EXCLUIDO_DATOS_INSUFICIENTES
    bt_cfg = BacktestRunConfig(
        start_utc=start_active,
        end_utc=end_utc + 86400,
        warmup_days=3,
        modalities=["GOLD_LIQUIDITY_TREND", "GOLD_LIQUIDITY_FREE"],
        checkpoint_interval_events=500,
    )

    res_full = runner.run(bt_cfg, run_id="bt_full")
    assert res_full["status"] == "COMPLETED"
    rep = res_full["report"]
    summary = rep["summary"]

    # 1) DB viva de NanoLiquidity intacta (aislamiento estricto)
    from nanoliquidity.db import Database
    live_db = Database(cfg["db_path"])
    assert len(live_db.query_all("SELECT * FROM positions")) == 0
    assert len(live_db.query_all("SELECT * FROM signals")) == 0

    # 2) Hubo operaciones reales y todas ocurrieron >= start_active (0 durante warmup)
    assert summary["closed_count"] >= 1
    assert all(int(t["open_time_utc"]) >= start_active for t in rep["trades"])
    assert summary["verified_trades"] >= 1  # Ticks reales cargados en XAUUSD

    # 3) Días válidos, días en cero y día faltante separado
    assert summary["valid_operational_days"] >= 2
    assert summary["excluded_insufficient_data_days"] >= 1
    assert summary["zero_trade_days"] >= 1
    assert summary["avg_daily_net_usd"] == pytest.approx(round(summary["net_usd"] / summary["valid_operational_days"], 2), abs=0.02)

    # 4) Gráfico de operación histórica sin fuga futura y exportaciones
    first_pid = int(rep["trades"][0]["position_id"])
    chart_payload = get_backtest_trade_chart(wh, store, "bt_full", first_pid, "M5")
    assert len(chart_payload["bars"]) > 0
    assert all(int(lv["available_from_utc"]) <= int(rep["trades"][0]["open_time_utc"]) for lv in chart_payload["levels"])

    fn_csv, _, raw_csv = export_backtest_data(store, "bt_full", "trades")
    assert fn_csv.endswith(".csv") and b"position_id" in raw_csv
    fn_daily, _, raw_daily = export_backtest_data(store, "bt_full", "daily")
    assert fn_daily.endswith(".csv") and b"EXCLUIDO_DATOS_INSUFICIENTES" in raw_daily
    fn_json, _, raw_json = export_backtest_data(store, "bt_full", "json")
    assert fn_json.endswith(".json") and json.loads(raw_json.decode("utf-8"))["summary"]["run_id"] == "bt_full"

    # 5) Pausa y reanudación con checkpoints producen el mismo resultado exacto
    paused_once = {"done": False}

    def _pause_mid_run(ev: dict) -> None:
        if not paused_once["done"] and ev["processed_events"] >= 1500:
            paused_once["done"] = True
            store.request_pause("bt_pausable")

    res_p = runner.run(bt_cfg, run_id="bt_pausable", progress_cb=_pause_mid_run)
    assert res_p["status"] == "PAUSED"
    res_resumed = runner.run(bt_cfg, run_id="bt_pausable", resume=True)
    assert res_resumed["status"] == "COMPLETED"
    assert res_resumed["report"]["summary"]["closed_count"] == summary["closed_count"]
    assert res_resumed["report"]["summary"]["net_usd"] == pytest.approx(summary["net_usd"], abs=1e-6)


def test_mandatory_strategic_parity_demo_trace_vs_virtual_replay(temp_env):
    """Audita paridad estricta: los mismos ciclos grabados en Demo producen 0 diferencias al reproducirse en Backtest."""
    tmp_path, cfg_path, cfg, gw = temp_env
    t_now = int(datetime(2026, 12, 4, 10, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    prev_day = int(datetime(2026, 12, 2, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())

    # XAUUSD H1 ALCISTA (>= 20 velas cerradas previas)
    h1_t0 = (t_now - 3600) - 22 * 3600
    h1_seq = [(3700, 3702, 3698, 3700)] * 8 + [
        (3700, 3702, 3698, 3701), (3701, 3702, 3696, 3697), (3697, 3698, 3690, 3692),  # SL1=3690
        (3692, 3700, 3691, 3699), (3699, 3704, 3698, 3703), (3703, 3710, 3702, 3708),  # SH1=3710
        (3708, 3709, 3700, 3702), (3702, 3703, 3695, 3696),                            # SL2=3695 > SL1
        (3696, 3708, 3695, 3706), (3706, 3718, 3705, 3715), (3715, 3725, 3712, 3722),  # SH2=3725 > SH1
        (3722, 3723, 3718, 3720),
    ]
    h1_bars = [make_bar("XAUUSD", "H1", h1_t0 + i * 3600, *p) for i, p in enumerate(h1_seq)]

    m5_bars = []
    t = prev_day
    while t < t_now - 9 * 300:
        m5_bars.append(make_bar("XAUUSD", "M5", t, 3720.0, 3750.0, 3700.0, 3715.0))
        t += 300
    sw_seq = [
        (3702.0, 3703.0, 3701.0, 3702.5),
        (3702.5, 3704.0, 3702.0, 3703.5),
        (3703.5, 3704.8, 3703.0, 3704.0),  # SH M5 = 3704.8
        (3704.0, 3704.5, 3701.5, 3702.0),
        (3702.0, 3703.0, 3700.5, 3701.0),
        (3701.0, 3702.0, 3700.2, 3700.5),
    ]
    for i, p in enumerate(sw_seq):
        m5_bars.append(make_bar("XAUUSD", "M5", t_now - (9 - i) * 300, *p))

    m15_bars = [make_bar("XAUUSD", "M15", t_now - (20 - i) * 900, 3710.0, 3720.0, 3705.0, 3712.0) for i in range(20)]
    m1_bars = [make_bar("XAUUSD", "M1", (t_now - 3 * 300) - (40 - i) * 60, 3701.0, 3702.0, 3700.5, 3701.2) for i in range(40)]

    nas_m5 = [make_bar("NAS100", "M5", t_now - (40 - i) * 300, 27060.0, 27080.0, 27050.0, 27070.0) for i in range(40)]
    nas_m15 = [make_bar("NAS100", "M15", t_now - (20 - i) * 900, 27060.0, 27080.0, 27050.0, 27070.0) for i in range(20)]
    nas_m1 = [make_bar("NAS100", "M1", t_now - (40 - i) * 60, 27065.0, 27085.0, 27055.0, 27075.0) for i in range(40)]

    gw.bars[("XAUUSD", "H1")] = h1_bars
    gw.bars[("XAUUSD", "M15")] = m15_bars
    gw.bars[("XAUUSD", "M5")] = list(m5_bars)
    gw.bars[("XAUUSD", "M1")] = list(m1_bars)
    gw.bars[("NAS100", "M15")] = nas_m15
    gw.bars[("NAS100", "M5")] = list(nas_m5)
    gw.bars[("NAS100", "M1")] = list(nas_m1)

    initial_bars = {k: list(v) for k, v in gw.bars.items()}
    start_ts = t_now - 3 * 300
    gw.now_utc = start_ts
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", start_ts, start_ts * 1000, 3700.4, 3700.5)
    gw.ticks["NAS100"] = QuoteTick("NAS100", start_ts, start_ts * 1000, 27074.5, 27075.0)

    cfg_demo = copy.deepcopy(cfg)
    cfg_demo["operational_mode"] = OperationalMode.DEMO_ORDERS.value
    save_config_atomic(cfg_path, cfg_demo)

    trace_path = tmp_path / "demo_trace.jsonl"
    recorder = ParityRecorder(trace_path, cfg_demo)

    eng = NanoLiquidityEngine(cfg_path, gw=gw, demo_orders_authorized=True, parity_recorder=recorder)
    eng.startup(now_utc=start_ts)
    iso = datetime.fromtimestamp(t_now + 3600, tz=UTC).isoformat()
    with eng.db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO news_health VALUES(1,'FAIRECONOMY_FF_JSON','OK',?,?,?,?,0,'OK')",
            (iso, iso, start_ts - 86400, t_now + 86400),
        )
    eng.last_calendar_refresh_utc = start_ts
    eng.run_once(now_utc=start_ts)

    # Barrido + reclaim M5 -> pivote M1 (2+2) y ruptura confirmada M1 dentro de 15m
    b_sweep = make_bar("XAUUSD", "M5", t_now - 3 * 300, 3700.5, 3701.2, 3698.5, 3700.8)
    gw.bars[("XAUUSD", "M5")].append(b_sweep)
    gw.now_utc = b_sweep.close_time
    for k in range(5):
        gw.bars[("XAUUSD", "M1")].append(make_bar("XAUUSD", "M1", b_sweep.open_time + k * 60, 3700.2, 3701.0, 3699.5, 3700.6))
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3700.7, 3700.8)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27074.5, 27075.0)
    eng.run_once(now_utc=gw.now_utc)

    # Velas M1 después del reclaim formando Swing High 2+2 (3702.5) y rompiendo al cierre 6
    m1_after = [
        (3700.8, 3701.4, 3700.6, 3701.2),
        (3701.2, 3701.9, 3701.0, 3701.7),
        (3701.7, 3702.5, 3701.5, 3702.0),
        (3702.0, 3702.2, 3701.2, 3701.4),
        (3701.4, 3701.9, 3701.1, 3701.7),
    ]
    for k, px in enumerate(m1_after):
        gw.bars[("XAUUSD", "M1")].append(make_bar("XAUUSD", "M1", b_sweep.close_time + k * 60, *px))
    gw.now_utc = b_sweep.close_time + 5 * 60
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3701.6, 3701.7)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27074.5, 27075.0)
    eng.run_once(now_utc=gw.now_utc)

    m1_trig = make_bar("XAUUSD", "M1", b_sweep.close_time + 5 * 60, 3701.7, 3703.4, 3701.6, 3703.2)
    gw.bars[("XAUUSD", "M1")].append(m1_trig)
    gw.now_utc = m1_trig.close_time
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3703.1, 3703.2)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27074.5, 27075.0)
    eng.run_once(now_utc=gw.now_utc)
    eng.shutdown()

    # Reproducir la traza exacta usando el adaptador BACKTEST + VirtualBrokerGateway
    news_health_row = {"status": "OK", "source": "FAIRECONOMY_FF_JSON", "coverage_start_utc": start_ts - 86400, "coverage_end_utc": t_now + 86400}
    from tests.conftest import ROOT_DIR
    report = verify_trace_parity(
        trace_path=trace_path,
        specs={"XAUUSD": default_xau_spec(), "NAS100": default_nas_spec()},
        initial_bars=initial_bars,
        news_events=[],
        news_health_row=news_health_row,
        work_dir=tmp_path / "parity_replay",
        root_dir=ROOT_DIR,
    )
    assert report.identical_engine_class is True
    assert report.strategic_parity_ok is True, f"Mismatches: {report.mismatches}"
    assert report.expected_signals == 2
    assert report.expected_attempts == 1
    assert report.expected_signals == report.replayed_signals
    assert report.expected_transitions == report.replayed_transitions
    assert report.expected_attempts == report.replayed_attempts
    assert len(report.code_manifest["module_hashes"]) == 6
