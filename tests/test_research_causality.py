"""Pruebas unitarias de causalidad, ausencia de lookahead y cordura estadística para el módulo research/."""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

from nanoliquidity.models import Bar
from nanoliquidity.time_utils import TZ_NY, UTC
from research.phase1_inventory import build_causal_h4_from_h1
from research.phase2_levels import build_chung_bellotti_levels
from research.phase3_events_and_momentum import build_noise_area_table
from research.phase5_paths import measure_event_paths_ohlc
from research.phase6_stats import mark_independent_opportunities


def test_causal_h4_no_future_lookahead() -> None:
    t0 = int(datetime(2025, 3, 10, 0, 0, tzinfo=UTC).timestamp())
    rows = []
    for i in range(8):
        ot = t0 + i * 3600
        ct = ot + 3600
        rows.append(
            {
                "open_time": ot,
                "close_time": ct,
                "open": 100.0 + i,
                "high": 102.0 + i,
                "low": 99.0 + i,
                "close": 101.0 + i,
                "tick_volume": 100,
                "spread": 10,
            }
        )
    h4 = build_causal_h4_from_h1(pd.DataFrame(rows))
    assert not h4.empty
    for _, r in h4.iterrows():
        assert int(r["confirmed_at_utc"]) == int(r["close_time"])
        assert int(r["confirmed_at_utc"]) >= int(r["open_time"]) + 3600


def test_chung_bellotti_clean_state_and_immutable_bounds() -> None:
    t0 = int(datetime(2025, 4, 1, 0, 0, tzinfo=UTC).timestamp())
    bars: list[Bar] = []
    for i in range(120):
        px = 2000.0 + (i % 15) * 0.8
        bars.append(
            Bar(
                symbol="XAUUSD",
                timeframe="M15",
                open_time=t0 + i * 900,
                close_time=t0 + (i + 1) * 900,
                open=px,
                high=px + 1.5,
                low=px - 1.5,
                close=px + 0.2,
                tick_volume=50,
                spread=12,
            )
        )
    lvls = build_chung_bellotti_levels("XAUUSD", bars, timeframe="M15", lookback_w=32, tick_size=0.01)
    assert len(lvls) > 0
    for lv in lvls:
        # Cero sesgo de supervivencia pre-mutado al devolver niveles
        assert lv.status == "ACTIVE"
        assert lv.prev_bounces == 0
        assert lv.prev_penetrations == 0
        assert lv.available_from_utc > lv.formed_at_utc
        assert lv.zone_low < lv.zone_high


def test_noise_area_strict_shift1_no_same_day_lookahead() -> None:
    # Construimos 8 días RTH en NY para NAS100
    rows = []
    start_day = datetime(2025, 5, 1, 9, 30, tzinfo=TZ_NY)
    for d in range(8):
        day_dt = start_day + timedelta(days=d)
        for m in range(0, 120):  # 09:30 -> 11:29 NY
            dt_m = day_dt + timedelta(minutes=m)
            ot = int(dt_m.astimezone(UTC).timestamp())
            px = 20000.0 + d * 10.0 + m * 0.5
            rows.append(
                {
                    "open_time": ot,
                    "close_time": ot + 60,
                    "open": px,
                    "high": px + 2.0,
                    "low": px - 2.0,
                    "close": px + 0.3,
                    "tick_volume": 10,
                }
            )
    df1 = pd.DataFrame(rows)
    df2 = df1.copy()
    # Perturbamos drásticamente el último día (día 7) después de las 09:31
    last_day_start = int((start_day + timedelta(days=7, minutes=2)).astimezone(UTC).timestamp())
    mask_last = df2["open_time"] >= last_day_start
    df2.loc[mask_last, "close"] = df2.loc[mask_last, "close"] + 900.0

    na1 = build_noise_area_table("NAS100", df1, lookback_days=14)
    na2 = build_noise_area_table("NAS100", df2, lookback_days=14)
    assert len(na1) > 0
    # Para cada minuto del día 7, noise_sigma debe ser IDÉNTICA porque sigma depende solo de días 0..6 (.shift(1))
    last_day_close_times = df1.loc[df1["open_time"] >= int((start_day + timedelta(days=7)).astimezone(UTC).timestamp()), "close_time"]
    for ct in last_day_close_times:
        ct_i = int(ct)
        if ct_i in na1 and ct_i in na2:
            assert na1[ct_i]["noise_sigma"] == na2[ct_i]["noise_sigma"]
            assert na1[ct_i]["noise_upper"] == na2[ct_i]["noise_upper"]
            assert na1[ct_i]["noise_lower"] == na2[ct_i]["noise_lower"]


def test_barrier_sl_first_causality_and_ambiguity() -> None:
    t0 = int(datetime(2025, 6, 1, 14, 0, tzinfo=UTC).timestamp())
    # Barra 0 en t0 toca SL (98.0) Y TP 2R (105.0) simultáneamente -> SL-first + ambig=True
    m1_rows = [
        {"open_time": t0, "close_time": t0 + 60, "open": 100.0, "high": 106.0, "low": 97.5, "close": 105.0, "spread": 10},
        {"open_time": t0 + 60, "close_time": t0 + 120, "open": 105.0, "high": 108.0, "low": 104.0, "close": 107.0, "spread": 10},
    ]
    # Para extender hasta 120m sin errores
    for k in range(2, 125):
        ot = t0 + k * 60
        m1_rows.append({"open_time": ot, "close_time": ot + 60, "open": 105.0, "high": 105.5, "low": 104.5, "close": 105.0, "spread": 10})

    ev = {
        "event_id": "test_ambig",
        "partition": "RESEARCH",
        "symbol": "XAUUSD",
        "scenario": "A_BOUNCE_SR",
        "direction": "BUY",
        "entry_utc": t0,
        "entry_date_utc": "2025-06-01",
        "entry_ym": "2025-06",
        "entry_ref_bid": 99.9,
        "sl_price": 98.0,
        "sl_dist_pts": 2.0,
        "ohlc_spread_px": 0.10,
    }
    spec = {"trade_tick_size": 0.01, "trade_tick_value": 1.0}
    res_df = measure_event_paths_ohlc([ev], pd.DataFrame(m1_rows), spec=spec, comm_rt_per_lot=0.0)
    assert len(res_df) == 1
    row = res_df.iloc[0]
    assert bool(row["sl_hit"]) is True
    assert bool(row["win_2_0r"]) is False
    assert bool(row["ambig_2_0r"]) is True
    assert bool(row["has_any_ohlc_ambiguity"]) is True


def test_declustering_minimum_spacing() -> None:
    t0 = 1_750_000_000
    df = pd.DataFrame(
        [
            {"symbol": "NAS100", "scenario": "C_SWEEP_RECLAIM", "direction": "BUY", "entry_utc": t0},
            {"symbol": "NAS100", "scenario": "C_SWEEP_RECLAIM", "direction": "BUY", "entry_utc": t0 + 600},
            {"symbol": "NAS100", "scenario": "C_SWEEP_RECLAIM", "direction": "SELL", "entry_utc": t0 + 600},
            {"symbol": "NAS100", "scenario": "C_SWEEP_RECLAIM", "direction": "BUY", "entry_utc": t0 + 1800},
        ]
    )
    out = mark_independent_opportunities(df, min_sep_sec=1800)
    assert out["is_independent"].tolist() == [True, False, True, True]
