"""Suite de regresión V1.3.2 — Hotfix de reloj virtual, diagnósticos forenses, recuperación segura y rendimiento."""

from __future__ import annotations

import copy
import json
import pickle
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from nanoliquidity.backtest import (
    BacktestRunConfig,
    BacktestRunner,
    BacktestStore,
    audit_run_recovery,
    get_run_error_diagnostic,
    load_backtest_report,
)
from nanoliquidity.clock import VirtualClock
from nanoliquidity.config import load_config, save_config_atomic
from nanoliquidity.dashboard_api import create_app, hash_password
from nanoliquidity.db import Database
from nanoliquidity.engine import NanoLiquidityEngine
from nanoliquidity.history_downloader import HistoryWarehouse
from nanoliquidity.models import Bar, ENGINE_VERSION, ModalityId
from nanoliquidity.time_utils import TZ_NY, UTC
from tests.conftest import ROOT_DIR, default_nas_spec, default_xau_spec, make_bar
from tests.test_backtest_and_parity import _write_bars_to_warehouse, _write_calendar_to_warehouse, _write_ticks_to_warehouse
from tests.test_v13_smc import _build_m5_warmup, _make_trend_h1_bars, _smc_cfg


def _build_cont_scenario(
    symbol: str,
    direction: str,
    day_act_start: int,
    *,
    pullback_hit_ts: int | None = None,
    identical_tp_then_fill_ts: int | None = None,
    spike_before_news_fill_ts: int | None = None,
    end_utc: int | None = None,
) -> tuple[dict[tuple[str, str], list[Bar]], list[tuple[int, float, float]], int, int]:
    """Construye histórico completo M1/M5/M15/H1 + ticks con patrón BOS+OB+FVG y emisión Limit determinista."""
    base = 3000.0 if symbol == "XAUUSD" else 20000.0
    step = 1.0 if symbol == "XAUUSD" else 10.0
    tick = 0.01 if symbol == "XAUUSD" else 0.1
    day_prev_start = day_act_start - 86400
    sim_end = end_utc or (day_act_start + 8 * 3600)

    h1_offset = (25.0 if direction == "BUY" else -25.0) * step
    h1_bars = [
        Bar(b.symbol, b.timeframe, b.open_time, b.close_time, b.open + h1_offset, b.high + h1_offset, b.low + h1_offset, b.close + h1_offset, b.tick_volume)
        for b in _make_trend_h1_bars(symbol, day_prev_start - 30 * 3600, direction, count=64)
    ]
    m5_prev: list[Bar] = []
    t = day_prev_start
    while t < day_act_start:
        if t == day_prev_start + 18 * 300:
            hi, lo = base + (60.0 if direction == "BUY" else 1.5) * step, base - (1.5 if direction == "BUY" else 60.0) * step
        else:
            hi, lo = base + 1.5 * step, base - 1.5 * step
        m5_prev.append(make_bar(symbol, "M5", t, base, hi, lo, base + (0.2 if direction == "BUY" else -0.2) * step))
        t += 300

    # Warmup activo + patrón BOS+OB+FVG que emite orden LIMIT al cierre de la última vela del patrón
    warmup_act = _build_m5_warmup(symbol, day_act_start, 14, base, tick)
    lt = warmup_act[-1].open_time
    if direction == "BUY":
        seq = [
            (base, base + 0.5 * step, base - 2.0 * step, base - 0.5 * step),
            (base - 0.5 * step, base + 1.0 * step, base - 1.2 * step, base + 0.8 * step),
            (base + 0.8 * step, base + 2.0 * step, base + 0.2 * step, base + 1.5 * step),  # SH +2*step
            (base + 1.5 * step, base + 1.6 * step, base + 0.5 * step, base + 0.8 * step),
            (base + 0.8 * step, base + 1.2 * step, base + 0.3 * step, base + 0.6 * step),
            (base + 0.6 * step, base + 0.9 * step, base - 0.5 * step, base - 0.1 * step),  # OB bajista
            (base - 0.1 * step, base + 6.5 * step, base - 0.2 * step, base + 6.0 * step),  # BOS BUY + desplazamiento
            (base + 6.0 * step, base + 7.5 * step, base + 3.0 * step, base + 7.0 * step),  # Cierra FVG [0.9, 3.0] -> limit 50% @ +1.95*step
        ]
    else:
        seq = [
            (base, base + 2.0 * step, base - 0.5 * step, base + 0.5 * step),
            (base + 0.5 * step, base + 1.2 * step, base - 1.0 * step, base - 0.8 * step),
            (base - 0.8 * step, base - 0.2 * step, base - 2.0 * step, base - 1.5 * step),  # SL -2*step
            (base - 1.5 * step, base - 0.5 * step, base - 1.6 * step, base - 0.8 * step),
            (base - 0.8 * step, base - 0.3 * step, base - 1.2 * step, base - 0.6 * step),
            (base - 0.6 * step, base + 0.5 * step, base - 0.9 * step, base + 0.1 * step),  # OB alcista
            (base + 0.1 * step, base + 0.2 * step, base - 6.5 * step, base - 6.0 * step),  # BOS SELL + desplazamiento
            (base - 6.0 * step, base - 3.0 * step, base - 7.5 * step, base - 7.0 * step),  # Cierra FVG [-3.0, -0.9] -> limit 50% @ -1.95*step
        ]
    for i, ohlc in enumerate(seq):
        warmup_act.append(make_bar(symbol, "M5", lt + (i + 1) * 300, *ohlc))
    emit_ts = warmup_act[-1].close_time
    lim_px = base + (1.95 if direction == "BUY" else -1.95) * step
    hold_px = base + (6.8 if direction == "BUY" else -6.8) * step
    cur_t = warmup_act[-1].open_time + 300
    while cur_t < sim_end:
        warmup_act.append(make_bar(symbol, "M5", cur_t, hold_px, hold_px + 0.5 * step, hold_px - 0.5 * step, hold_px))
        cur_t += 300

    m5_all = m5_prev + warmup_act
    m1_all: list[Bar] = []
    for b5 in m5_all:
        for j in range(5):
            mt = b5.open_time + j * 60
            if b5.open_time >= emit_ts:
                m1_all.append(make_bar(symbol, "M1", mt, hold_px, hold_px + 0.4 * step, hold_px - 0.4 * step, hold_px))
            else:
                m1_all.append(make_bar(symbol, "M1", mt, b5.open, b5.high, b5.low, b5.close))
    m15_all = [make_bar(symbol, "M15", day_prev_start - 12 * 900 + k * 900, base, base + 1.5 * step, base - 1.5 * step, base) for k in range(int((sim_end - (day_prev_start - 12 * 900)) // 900) + 2)]

    # Construir ticks coherentes por minuto después del warmup y eventos puntuales intra-ms
    sp = 0.2 if symbol == "XAUUSD" else 0.5
    ticks: list[tuple[int, float, float]] = []
    for bm in m1_all:
        if bm.open_time >= day_act_start - 300:
            ticks.append((bm.close_time * 1000, bm.close, round(bm.close + sp, 2)))
    if spike_before_news_fill_ts is not None:
        # Tick durante ventana de latencia (e.g. +200ms) cruzando limit
        bid_p = lim_px - 0.4 * step if direction == "BUY" else lim_px + 0.4 * step
        ticks.append((spike_before_news_fill_ts, bid_p, round(bid_p + sp, 2)))
    if pullback_hit_ts is not None:
        # Tick en pullback (justo en o después del borde) que cruzaría limit si no hubiera sido cancelada
        bid_p = lim_px - 0.4 * step if direction == "BUY" else lim_px + 0.4 * step
        ticks.append((pullback_hit_ts, bid_p, round(bid_p + sp, 2)))
    if identical_tp_then_fill_ts is not None:
        # Dos ticks con timestamp idéntico en ms: 1) alcanza TP estructural (+62*step), 2) cae a limit!
        tp_cross = base + (62.0 if direction == "BUY" else -62.0) * step
        ticks.append((identical_tp_then_fill_ts, tp_cross, round(tp_cross + sp, 2)))
        lim_cross = lim_px - 0.4 * step if direction == "BUY" else lim_px + 0.4 * step
        ticks.append((identical_tp_then_fill_ts, lim_cross, round(lim_cross + sp, 2)))

    ticks.sort(key=lambda r: r[0])

    other = "NAS100" if symbol == "XAUUSD" else "XAUUSD"
    other_px = 20000.0 if other == "NAS100" else 3000.0
    other_m1 = [make_bar(other, "M1", day_prev_start + k * 60, other_px, other_px + 1.0, other_px - 1.0, other_px) for k in range(int((sim_end - day_prev_start) // 60) + 1)]
    other_ticks = [(b.close_time * 1000, b.close, round(b.close + 0.5, 2)) for b in other_m1 if b.open_time >= day_act_start - 300]

    bars_map = {
        (symbol, "M1"): m1_all,
        (symbol, "M5"): m5_all,
        (symbol, "M15"): m15_all,
        (symbol, "H1"): h1_bars,
        (other, "M1"): other_m1,
    }
    return bars_map, ticks, other_ticks, emit_ts


# ---------------------------------------------------------------------------
# 1 & 2. Reproducción real en BacktestRunner + límites BUY/SELL LIMIT
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("direction", ["BUY", "SELL"])
def test_v13_2_backtest_runner_clock_monotonic_across_news_latency_identical_ts_and_expiry(tmp_path: Path, direction: str, monkeypatch):
    """Reproduce el crash exacto de reloj virtual en BacktestRunner con órdenes BUY/SELL LIMIT pendientes ante noticias, latencia, ticks idénticos y expiración."""
    day_act = int(datetime(2026, 10, 20, 9, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    end_u = day_act + 6 * 3600
    emit_approx = day_act + 21 * 300  # 14 warmup + 7 seq + 1 ~= 22 velas M5
    news_start = emit_approx + 600    # exactamente sobre un cierre M1 futuro mientras la LIMIT sigue activa!

    # A) Noticias en t == cierre M1 con latencia 0ms y tick simultáneo al borde (t_ms)
    bars_map, ticks_xau, ticks_nas, emit_ts = _build_cont_scenario(
        "XAUUSD",
        direction,
        day_act,
        pullback_hit_ts=news_start * 1000,
        end_utc=end_u,
    )
    assert emit_ts < news_start

    cfg_path, _ = _smc_cfg(tmp_path, enabled_mods=[ModalityId.XAUUSD_SMC_CONTINUATION.value])
    wh = HistoryWarehouse(tmp_path / "wh")
    wh.save_spec_snapshot("XAUUSD", default_xau_spec(), {"commission_round_trip_per_lot": 7.34, "slippage_buffer_ticks": 1})
    wh.save_spec_snapshot("NAS100", default_nas_spec(), {"commission_round_trip_per_lot": 0.0, "slippage_buffer_ticks": 2})
    for (s, tf), arr in bars_map.items():
        _write_bars_to_warehouse(wh, s, tf, arr)
    _write_ticks_to_warehouse(wh, "XAUUSD", ticks_xau)
    _write_ticks_to_warehouse(wh, "NAS100", ticks_nas)
    _write_calendar_to_warehouse(
        wh,
        [{
            "event_id": "nfp_boundary",
            "title": "USD CPI News",
            "currency": "USD",
            "impact": "High",
            "event_utc": news_start + 900,
            "block_start_utc": news_start,
            "block_end_utc": news_start + 1800,
            "source": "TEST",
            "forecast": "3.0",
            "previous": "3.0",
        }],
    )

    seen_clocks: list[float] = []
    orig_set_time = VirtualClock.set_time

    def _spy_set_time(self, ts_utc: float) -> None:
        seen_clocks.append(float(ts_utc))
        orig_set_time(self, ts_utc)

    monkeypatch.setattr(VirtualClock, "set_time", _spy_set_time)

    # Verificar además que nunca se llama run_once con timestamp t > vbroker._last_advance_utc
    orig_run_once = NanoLiquidityEngine.run_once
    desync_calls: list[tuple[float, float]] = []

    def _spy_run_once(self, now_utc: int | None = None):
        if hasattr(self.gw, "_last_advance_utc"):
            clk_t = float(self.clock.now_utc())
            vb_t = float(self.gw._last_advance_utc)
            if abs(clk_t - vb_t) > 1e-6:
                desync_calls.append((clk_t, vb_t))
        return orig_run_once(self, now_utc=now_utc)

    monkeypatch.setattr(NanoLiquidityEngine, "run_once", _spy_run_once)

    store = BacktestStore(tmp_path / "bt_news0")
    runner = BacktestRunner(cfg_path, wh, store, root_dir=tmp_path)
    res_zero = runner.run(
        BacktestRunConfig(
            start_utc=day_act,
            end_utc=end_u,
            warmup_days=1,
            modalities=[ModalityId.XAUUSD_SMC_CONTINUATION.value],
            min_rr=2.0,
            latency_ms=0,
            use_ticks_if_available=True,
            apply_news_filter=True,
        ),
        run_id=f"bt_news_{direction}_0",
    )
    assert res_zero["status"] == "COMPLETED"
    assert desync_calls == []
    assert all(seen_clocks[i] >= seen_clocks[i - 1] for i in range(1, len(seen_clocks)))
    rep_zero = res_zero["report"]
    # Orden limit cancelada limpiamente por NEWS_BLOCK_START antes del tick simultáneo en news_start!
    assert rep_zero["summary"]["closed_count"] == 0
    assert rep_zero["summary"]["orders_summary"]["limit_cancelled"] >= 1

    # B) Latencia de cancelación 500ms: si un tick cruza limit a +200ms (antes de que llegue la cancelación a +500ms), llena;
    #    si cruza limit a +1000ms (> 500ms), cancelación ya arribó y bloquea el fill!
    wh_lat = HistoryWarehouse(tmp_path / "wh_lat")
    wh_lat.save_spec_snapshot("XAUUSD", default_xau_spec(), {"commission_round_trip_per_lot": 7.34, "slippage_buffer_ticks": 1})
    wh_lat.save_spec_snapshot("NAS100", default_nas_spec(), {"commission_round_trip_per_lot": 0.0, "slippage_buffer_ticks": 2})
    bars_lat, ticks_lat_fill, ticks_nas_l, _ = _build_cont_scenario(
        "XAUUSD", direction, day_act, spike_before_news_fill_ts=news_start * 1000 + 200, end_utc=end_u
    )
    for (s, tf), arr in bars_lat.items():
        _write_bars_to_warehouse(wh_lat, s, tf, arr)
    _write_ticks_to_warehouse(wh_lat, "XAUUSD", ticks_lat_fill)
    _write_ticks_to_warehouse(wh_lat, "NAS100", ticks_nas_l)
    _write_calendar_to_warehouse(
        wh_lat,
        [{"event_id": "nfp_lat", "title": "USD CPI News", "currency": "USD", "impact": "High", "event_utc": news_start + 900, "block_start_utc": news_start, "block_end_utc": news_start + 1800, "source": "TEST", "forecast": "3.0", "previous": "3.0"}],
    )
    runner_lat = BacktestRunner(cfg_path, wh_lat, BacktestStore(tmp_path / "bt_lat"), root_dir=tmp_path)
    res_lat = runner_lat.run(
        BacktestRunConfig(start_utc=day_act, end_utc=end_u, warmup_days=1, modalities=[ModalityId.XAUUSD_SMC_CONTINUATION.value], min_rr=2.0, latency_ms=500, use_ticks_if_available=True, apply_news_filter=True),
        run_id=f"bt_lat_{direction}",
    )
    assert res_lat["status"] == "COMPLETED"
    assert res_lat["report"]["summary"]["closed_count"] + res_lat["report"]["summary"]["open_remaining_count"] == 1

    # C) Ticks con timestamp idéntico en ms (TP primero en mismo ms -> cancela limit en segundo tick del mismo ms) y Expiración
    wh_id = HistoryWarehouse(tmp_path / "wh_id")
    wh_id.save_spec_snapshot("XAUUSD", default_xau_spec(), {"commission_round_trip_per_lot": 7.34, "slippage_buffer_ticks": 1})
    wh_id.save_spec_snapshot("NAS100", default_nas_spec(), {"commission_round_trip_per_lot": 0.0, "slippage_buffer_ticks": 2})
    bars_id, ticks_id, ticks_nas_i, _ = _build_cont_scenario(
        "XAUUSD", direction, day_act, identical_tp_then_fill_ts=(emit_ts + 120) * 1000, end_utc=end_u
    )
    for (s, tf), arr in bars_id.items():
        _write_bars_to_warehouse(wh_id, s, tf, arr)
    _write_ticks_to_warehouse(wh_id, "XAUUSD", ticks_id)
    _write_ticks_to_warehouse(wh_id, "NAS100", ticks_nas_i)
    runner_id = BacktestRunner(cfg_path, wh_id, BacktestStore(tmp_path / "bt_id"), root_dir=tmp_path)
    res_id = runner_id.run(
        BacktestRunConfig(start_utc=day_act, end_utc=end_u, warmup_days=1, modalities=[ModalityId.XAUUSD_SMC_CONTINUATION.value], min_rr=2.0, use_ticks_if_available=True, apply_news_filter=False),
        run_id=f"bt_ident_{direction}",
    )
    assert res_id["status"] == "COMPLETED"
    assert res_id["report"]["summary"]["closed_count"] == 0
    assert res_id["report"]["summary"]["orders_summary"]["limit_cancelled"] >= 1


def test_v13_2_backtest_runner_smc_window_end_weekly_close_and_expiry(tmp_path: Path):
    """Prueba en BacktestRunner real fin de ventana NAS100 (16:00 NY), cierre semanal viernes (16:40 NY) y expiración 12 velas."""
    # Viernes 2026-10-23 15:10 NY -> patrón NAS100 emite orden ~15:25 NY, cae en 16:00 NY (SMC_WINDOW_END)
    fri_start = int(datetime(2026, 10, 23, 14, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    win_end_ny = int(datetime(2026, 10, 23, 16, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    fri_end = int(datetime(2026, 10, 23, 17, 15, tzinfo=TZ_NY).astimezone(UTC).timestamp())

    bars_nas, ticks_nas, ticks_xau, _ = _build_cont_scenario(
        "NAS100", "BUY", fri_start, pullback_hit_ts=win_end_ny * 1000, end_utc=fri_end
    )
    cfg_path, _ = _smc_cfg(tmp_path, enabled_mods=[ModalityId.NAS100_SMC_CONTINUATION.value, ModalityId.XAUUSD_SMC_CONTINUATION.value])
    wh = HistoryWarehouse(tmp_path / "wh_w")
    wh.save_spec_snapshot("XAUUSD", default_xau_spec(), {"commission_round_trip_per_lot": 7.34, "slippage_buffer_ticks": 1})
    wh.save_spec_snapshot("NAS100", default_nas_spec(), {"commission_round_trip_per_lot": 0.0, "slippage_buffer_ticks": 2})
    for (s, tf), arr in bars_nas.items():
        _write_bars_to_warehouse(wh, s, tf, arr)
    _write_ticks_to_warehouse(wh, "NAS100", ticks_nas)
    _write_ticks_to_warehouse(wh, "XAUUSD", ticks_xau)

    runner = BacktestRunner(cfg_path, wh, BacktestStore(tmp_path / "bt_win"), root_dir=tmp_path)
    res_w = runner.run(
        BacktestRunConfig(start_utc=fri_start, end_utc=fri_end, warmup_days=1, modalities=[ModalityId.NAS100_SMC_CONTINUATION.value], min_rr=2.0, use_ticks_if_available=True, apply_news_filter=False),
        run_id="bt_smc_window",
    )
    assert res_w["status"] == "COMPLETED"
    assert res_w["report"]["summary"]["closed_count"] == 0
    assert res_w["report"]["summary"]["orders_summary"]["limit_cancelled"] >= 1

    # Cierre semanal XAUUSD viernes 16:40 NY (16:55 - 15 min) + expiración previa si transcurren > 60 min
    xau_fri = int(datetime(2026, 10, 23, 14, 15, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    wc_block = int(datetime(2026, 10, 23, 16, 40, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    bars_xau_w, ticks_xau_w, ticks_nas_w, _ = _build_cont_scenario(
        "XAUUSD", "SELL", xau_fri, pullback_hit_ts=wc_block * 1000, end_utc=fri_end
    )
    wh_wc = HistoryWarehouse(tmp_path / "wh_wc")
    wh_wc.save_spec_snapshot("XAUUSD", default_xau_spec(), {"commission_round_trip_per_lot": 7.34, "slippage_buffer_ticks": 1})
    wh_wc.save_spec_snapshot("NAS100", default_nas_spec(), {"commission_round_trip_per_lot": 0.0, "slippage_buffer_ticks": 2})
    for (s, tf), arr in bars_xau_w.items():
        _write_bars_to_warehouse(wh_wc, s, tf, arr)
    _write_ticks_to_warehouse(wh_wc, "XAUUSD", ticks_xau_w)
    _write_ticks_to_warehouse(wh_wc, "NAS100", ticks_nas_w)
    res_wc = BacktestRunner(cfg_path, wh_wc, BacktestStore(tmp_path / "bt_wc"), root_dir=tmp_path).run(
        BacktestRunConfig(start_utc=xau_fri, end_utc=fri_end, warmup_days=1, modalities=[ModalityId.XAUUSD_SMC_CONTINUATION.value], min_rr=2.0, use_ticks_if_available=True, apply_news_filter=False),
        run_id="bt_weekly_close",
    )
    assert res_wc["status"] == "COMPLETED"
    assert res_wc["report"]["summary"]["closed_count"] == 0
    assert res_wc["report"]["summary"]["orders_summary"]["limit_cancelled"] + res_wc["report"]["summary"]["orders_summary"]["limit_expired"] >= 1


# ---------------------------------------------------------------------------
# 3, 4 & 5. Diagnósticos inmediatos, recuperación segura y rendimiento
# ---------------------------------------------------------------------------
def test_v13_2_error_diagnostics_immediate_save_api_recovery_audit_and_perf(tmp_path: Path, monkeypatch):
    """Comprueba persistencia inmediata ante fallo, traceback, API/descarga JSON, política de recuperación y métricas de rendimiento."""
    day_act = int(datetime(2026, 10, 20, 9, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    end_u = day_act + 5 * 3600
    bars_map, ticks_xau, ticks_nas, emit_ts = _build_cont_scenario("XAUUSD", "BUY", day_act, end_utc=end_u)

    cfg_path, cfg = _smc_cfg(tmp_path, enabled_mods=[ModalityId.XAUUSD_SMC_CONTINUATION.value])
    wh = HistoryWarehouse(tmp_path / "wh_err")
    wh.save_spec_snapshot("XAUUSD", default_xau_spec(), {"commission_round_trip_per_lot": 7.34, "slippage_buffer_ticks": 1})
    wh.save_spec_snapshot("NAS100", default_nas_spec(), {"commission_round_trip_per_lot": 0.0, "slippage_buffer_ticks": 2})
    for (s, tf), arr in bars_map.items():
        _write_bars_to_warehouse(wh, s, tf, arr)
    _write_ticks_to_warehouse(wh, "XAUUSD", ticks_xau)
    _write_ticks_to_warehouse(wh, "NAS100", ticks_nas)

    store = BacktestStore(tmp_path / "data" / "backtests")
    runner = BacktestRunner(cfg_path, wh, store, root_dir=tmp_path)

    # 1) Fallo inyectado inmediatamente después de emitir la orden LIMIT (en evento no múltiplo de 200)
    orig_run_once = NanoLiquidityEngine.run_once

    def _boom_after_emit(self, now_utc: int | None = None):
        res = orig_run_once(self, now_utc=now_utc)
        if now_utc and now_utc >= emit_ts + 60:
            raise RuntimeError("Fallo simulado V1.3.2 tras emitir limit")
        return res

    with monkeypatch.context() as mc:
        mc.setattr(NanoLiquidityEngine, "run_once", _boom_after_emit)
        with pytest.raises(RuntimeError, match="Fallo simulado V1.3.2"):
            runner.run(
                BacktestRunConfig(start_utc=day_act, end_utc=end_u, warmup_days=1, modalities=[ModalityId.XAUUSD_SMC_CONTINUATION.value], min_rr=2.0, use_ticks_if_available=True, apply_news_filter=False, checkpoint_interval_events=100),
                run_id="bt_boom",
            )

    failed_row = store.get_run("bt_boom")
    assert failed_row is not None
    assert failed_row["status"] == "FAILED"
    assert failed_row["phase"] == "ERROR"
    assert failed_row["processed_events"] > 0
    assert failed_row["current_utc"] >= emit_ts + 60  # progreso guardado al instante sin esperar múltiplo de 200
    assert "Fallo simulado V1.3.2" in failed_row["error_message"]
    assert "Traceback" in failed_row["error_traceback"]
    assert (store.root / "bt_boom" / "error_diagnostic.json").exists()

    # Verificar negativa estricta de reanudación sobre FAILED o checkpoint legado desfasado
    rec_boom = audit_run_recovery(store, "bt_boom")
    assert rec_boom["recoverable"] is False and rec_boom["requires_restart"] is True
    with pytest.raises(RuntimeError, match="Recuperación segura rechazada"):
        runner.run(
            BacktestRunConfig(start_utc=day_act, end_utc=end_u, warmup_days=1, modalities=[ModalityId.XAUUSD_SMC_CONTINUATION.value], min_rr=2.0, use_ticks_if_available=True, apply_news_filter=False),
            run_id="bt_boom",
            resume=True,
        )

    # 2) Simular corrida histórica fallida heredada (solo error_message, sin error_diagnostics_json ni db_backup)
    legacy_rid = "bt_legacy_failed"
    leg_dir = store.root / legacy_rid
    leg_dir.mkdir(parents=True, exist_ok=True)
    leg_db = Database(leg_dir / "run.sqlite3")
    with leg_db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO positions(position_id,ticket,modality,magic,symbol,direction,volume,open_time_utc,close_time_utc,requested_entry,entry_price,sl_initial,tp_initial,sl_current,tp_current,expected_rr,fill_rr,risk_usd,status,updated_utc) VALUES(10031,10031,'XAUUSD_SMC_CONTINUATION',26130102,'XAUUSD','BUY',0.05,?,?,4100,4100,4090,4130,4090,4130,3.0,3.0,20.0,'CLOSED','2026-10-20T12:00:00Z')",
            (emit_ts + 500, emit_ts + 900),
        )
    leg_db.close()
    store.create_run(
        BacktestRunConfig(start_utc=day_act, end_utc=end_u, warmup_days=1, modalities=[ModalityId.XAUUSD_SMC_CONTINUATION.value], min_rr=2.0),
        {"engine_version": "1.3.1"},
        {},
        day_act - 86400,
        run_id=legacy_rid,
    )
    store.update_run(
        legacy_rid,
        status="FAILED",
        phase="ERROR",
        processed_events=64600,
        total_events=252971,
        current_utc=emit_ts + 950,
        checkpoint_utc=emit_ts,
        error_message="El reloj virtual no puede retroceder (1792498499.999 < 1792498500.0)",
    )
    with (leg_dir / "checkpoint.pkl").open("wb") as fh:
        pickle.dump({"next_idx": 64000, "last_t_utc": float(emit_ts), "vbroker_state": {"positions": [], "limit_orders": [], "balance": 10000.0, "deals": []}, "engine_state": {}}, fh)
    leg_diag = get_run_error_diagnostic(store, legacy_rid)
    assert leg_diag is not None
    assert "1792498499.999" in leg_diag["error_message"]
    assert leg_diag["recovery_audit"]["recoverable"] is False
    assert leg_diag["recovery_audit"]["db_audit"]["post_checkpoint_positions"] == 1

    # 3) Verificar endpoints FastAPI /runs, /error, /error/download y rechazo HTTP 409 en /resume
    live_db = Database(cfg["db_path"])
    with live_db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO auth_users VALUES('auditor', ?, 'OWNER', '2026-12-07T00:00:00Z', '2026-12-07T00:00:00Z')",
            (hash_password("NanoV132!"),),
        )
    live_db.close()
    app = create_app(cfg_path)
    client = TestClient(app)
    r_login = client.post("/api/auth/login", json={"username": "auditor", "password": "NanoV132!"})
    assert r_login.status_code == 200
    csrf = r_login.json()["csrf_token"]

    runs_list = client.get("/api/backtest/runs").json()["runs"]
    assert any(r["run_id"] == "bt_boom" and "Fallo simulado V1.3.2" in r["error_message"] for r in runs_list)
    assert any(r["run_id"] == legacy_rid and "1792498499.999" in r["error_message"] for r in runs_list)

    d_resp = client.get("/api/backtest/runs/bt_boom/error").json()
    assert d_resp["last_event"]["ts_utc"] >= emit_ts + 60
    assert d_resp["clock_and_broker"]["virtual_clock_utc"] == d_resp["clock_and_broker"]["vbroker_last_advance_utc"]
    assert len(d_resp["positions_and_orders"]["vbroker_limit_orders"]) >= 1
    assert "Fallo simulado V1.3.2" in d_resp["traceback"]

    dl_resp = client.get("/api/backtest/runs/bt_boom/error/download")
    assert dl_resp.status_code == 200 and "attachment" in dl_resp.headers.get("content-disposition", "")
    assert json.loads(dl_resp.content.decode("utf-8"))["run_id"] == "bt_boom"

    assert client.post(f"/api/backtest/runs/{legacy_rid}/resume", json={}, headers={"X-NL-CSRF": csrf}).status_code == 409

    # 4) Corrida limpia completa: desglose de rendimiento presente y coherente
    res_ok = runner.run(
        BacktestRunConfig(start_utc=day_act, end_utc=end_u, warmup_days=1, modalities=[ModalityId.XAUUSD_SMC_CONTINUATION.value], min_rr=2.0, use_ticks_if_available=True, apply_news_filter=False),
        run_id="bt_perf_ok",
    )
    perf = res_ok["report"].get("performance_breakdown") or {}
    for k in ("smc_engine_ms", "sqlite_queries_ms", "sqlite_query_count", "htf_structures_ms", "zone_updates_ms", "tick_processing_ms", "pending_orders_ms"):
        assert k in perf

    # 5) Auditoría no destructiva sobre bt_20261207_203341_d63690 real si existe en workspace
    prod_bt = ROOT_DIR / "data" / "backtests"
    if (prod_bt / "bt_20261207_203341_d63690" / "checkpoint.pkl").exists():
        prod_store = BacktestStore(prod_bt)
        real_audit = audit_run_recovery(prod_store, "bt_20261207_203341_d63690")
        assert real_audit["recoverable"] is False and real_audit["requires_restart"] is True
        real_diag = get_run_error_diagnostic(prod_store, "bt_20261207_203341_d63690")
        assert real_diag is not None and "1792498499.999" in real_diag["error_message"]
