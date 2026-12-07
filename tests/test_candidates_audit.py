"""Pruebas unitarias de causalidad, ejecución y consolidación para research/candidates_audit/."""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

from nanoliquidity.models import Bar
from nanoliquidity.time_utils import UTC
from research.candidates_audit.causal_levels import CausalCandidateLevel, build_causal_daily_pdh_pdl_levels
from research.candidates_audit.consolidation import annotate_cross_candidate_overlaps, consolidate_within_candidate
from research.candidates_audit.execution_and_paths import _compute_4r_plan, evaluate_events_ohlc
from research.candidates_audit.scanner import scan_candidates_causal


def _bar(tf: str, open_t: int, o: float, h: float, l: float, c: float, sp: int = 12) -> Bar:
    sec = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600, "H4": 14400}[tf]
    return Bar(
        symbol="XAUUSD",
        timeframe=tf,
        open_time=open_t,
        close_time=open_t + sec,
        open=o,
        high=h,
        low=l,
        close=c,
        tick_volume=100,
        spread=sp,
    )


def test_causal_m5_rejects_level_unavailable_before_bar_open() -> None:
    t0 = int(datetime(2025, 5, 1, 10, 0, tzinfo=UTC).timestamp())
    # Dos velas M5: prev5 [10:00-10:05] cierra <= zona; b5 [10:05-10:10] rompe arriba.
    prev5 = _bar("M5", t0, 2300.0, 2300.8, 2299.5, 2300.4)
    b5 = _bar("M5", t0 + 300, 2300.5, 2304.0, 2300.4, 2303.6)
    m1_bars = [_bar("M1", t0 + i * 60, 2300.0, 2304.0, 2299.5, 2303.6 if i == 9 else 2300.4) for i in range(10)]

    # Caso 1: nivel confirmado a las 10:07 (DESPUÉS del open de b5 = 10:05) -> debe ser rechazado causalmente
    lvl_intra = CausalCandidateLevel(
        level_id="NL:XAUUSD:H1_HIGH:TEST1",
        symbol="XAUUSD",
        candidate="CAND_A",
        level_type="H1_SWING_HIGH",
        category="H1_STRUCTURE",
        direction_side="HIGH",
        price=2301.0,
        zone_low=2300.5,
        zone_high=2301.5,
        formed_at_utc=t0 - 7200,
        available_from_utc=t0 + 420,  # 10:07 UTC > 10:05 UTC (b5.open_time)
        retro_formed_at_utc=t0 - 7200,
        computed_at_eval_utc=t0 + 420,
        expires_at_utc=t0 + 72 * 3600,
        operational_date="2025-05-01",
        origin_session="H1",
        causal_note="test",
    )
    a1, _, d1 = scan_candidates_causal(
        "XAUUSD", m1_bars, [prev5, b5], [lvl_intra], [], 0.01, 0.01, t0, t0 + 3600, "TEST"
    )
    assert len(a1) == 0
    assert any(x["reason"] == "CONTEMPORANEOUS_UNAVAILABLE_BEFORE_M5_OPEN" for x in d1)

    # Caso 2: nivel confirmado exactamente al abrir b5 (10:05) -> sí es causal
    lvl_prior = CausalCandidateLevel(
        **{**lvl_intra.__dict__, "level_id": "NL:XAUUSD:H1_HIGH:TEST2", "available_from_utc": t0 + 300, "computed_at_eval_utc": t0 + 300}
    )
    a2, _, _ = scan_candidates_causal(
        "XAUUSD", m1_bars, [prev5, b5], [lvl_prior], [], 0.01, 0.01, t0, t0 + 3600, "TEST"
    )
    assert len(a2) == 1
    assert a2[0]["candle_dir_coherent"] is True


def test_pdh_pdl_non_retroactive_eval_and_expiry_enforced() -> None:
    # Dos días completos de barras M5 + cierres H4 + M15 para tolerancia
    start = int(datetime(2025, 6, 2, 0, 0, tzinfo=UTC).timestamp())
    m5_bars: list[Bar] = []
    m15_bars: list[Bar] = []
    h4_bars: list[Bar] = []
    for k in range(288 * 3):  # 3 días
        ot = start + k * 300
        px = 2320.0 + (k % 24) * 0.4
        m5_bars.append(_bar("M5", ot, px, px + 0.6, px - 0.5, px + 0.2))
        if k % 3 == 0:
            m15_bars.append(_bar("M15", ot, px, px + 0.8, px - 0.7, px + 0.3))
        if k % 48 == 0:
            h4_bars.append(_bar("H4", ot, px, px + 2.0, px - 2.0, px + 0.5))

    lvls, retro = build_causal_daily_pdh_pdl_levels(
        "XAUUSD", m5_bars, m15_bars, h4_bars, 0.01, start, start + 3 * 86400
    )
    assert len(lvls) >= 2
    assert len(retro) == len(lvls)
    for lv in lvls:
        assert lv.available_from_utc >= lv.computed_at_eval_utc
        assert lv.available_from_utc >= lv.retro_formed_at_utc
        assert lv.expires_at_utc is not None
        assert lv.expires_at_utc > lv.available_from_utc

    pdhs = [x for x in lvls if x.level_type == "PDH"]
    if len(pdhs) >= 2:
        assert pdhs[0].expires_at_utc <= pdhs[1].available_from_utc


def test_contradictory_m5_breakout_candle_flagged_not_silently_dropped() -> None:
    t0 = int(datetime(2025, 5, 2, 12, 0, tzinfo=UTC).timestamp())
    # Gap alcista: prev5 cierra en 2300.0; b5 abre 2305.0 y cierra bajista en 2302.5 (aún > zone_high=2301.5)
    prev5 = _bar("M5", t0, 2299.5, 2300.5, 2299.2, 2300.0)
    b5 = _bar("M5", t0 + 300, 2305.0, 2305.2, 2302.0, 2302.5)
    m1_bars = [_bar("M1", t0 + i * 60, 2300.0, 2305.2, 2299.2, 2302.5) for i in range(10)]
    lvl = CausalCandidateLevel(
        level_id="NL:XAUUSD:H1_HIGH:GAP",
        symbol="XAUUSD",
        candidate="CAND_A",
        level_type="H1_SWING_HIGH",
        category="H1_STRUCTURE",
        direction_side="HIGH",
        price=2301.0,
        zone_low=2300.5,
        zone_high=2301.5,
        formed_at_utc=t0 - 7200,
        available_from_utc=t0 - 3600,
        retro_formed_at_utc=t0 - 7200,
        computed_at_eval_utc=t0 - 3600,
        expires_at_utc=t0 + 72 * 3600,
        operational_date="2025-05-02",
        origin_session="H1",
        causal_note="gap test",
    )
    a_ev, _, _ = scan_candidates_causal(
        "XAUUSD", m1_bars, [prev5, b5], [lvl], [], 0.01, 0.01, t0, t0 + 3600, "TEST"
    )
    assert len(a_ev) == 1
    assert a_ev[0]["direction"] == "BUY"
    assert a_ev[0]["candle_dir_coherent"] is False


def test_execution_prefill_sl_breach_time_close_and_4r_net_alignment() -> None:
    spec = {
        "trade_tick_size": 0.01,
        "trade_tick_value": 1.0,
        "point": 0.01,
        "volume_min": 0.01,
        "volume_step": 0.01,
        "volume_max": 100.0,
    }
    plan = _compute_4r_plan(
        is_buy=True,
        exec_px=2500.00,
        sl_px=2496.00,
        spread_px=0.12,
        tick_size=0.01,
        tick_val=1.0,
        comm_rt_per_lot=7.34,
        risk_budget_usd=25.0,
    )
    assert plan["planned_rr_net"] >= 4.0
    assert abs(plan["risk_net_est_usd"] - (plan["risk_gross_usd"] + plan["commission_usd"])) < 1e-3

    sig_t = int(datetime(2025, 7, 1, 10, 0, tzinfo=UTC).timestamp())
    # Evento 1: gap en apertura post-señal por debajo del SL -> REJECTED_PRE_FILL_SL_BREACH
    # Evento 2: ejecución válida plana durante 24h -> TIME_CLOSE (distinto de r_net_open_as_sl=-1.0)
    m1_rows = []
    for m in range(1500):
        ot = sig_t + m * 60
        if m == 0:
            # Barra post-señal para evento 1 (open=2490 <= sl=2495)
            m1_rows.append({"open_time": ot, "close_time": ot + 60, "open": 2490.0, "high": 2491.0, "low": 2489.0, "close": 2490.5, "spread": 12})
        else:
            m1_rows.append({"open_time": ot, "close_time": ot + 60, "open": 2500.0, "high": 2501.0, "low": 2499.0, "close": 2500.5, "spread": 12})
    m1_df = pd.DataFrame(m1_rows)

    ev_gap = {
        "event_id": "E1",
        "partition": "TEST",
        "candidate": "CAND_A",
        "direction": "BUY",
        "signal_utc": sig_t,
        "sl_price": 2495.0,
    }
    ev_flat = {
        "event_id": "E2",
        "partition": "TEST",
        "candidate": "CAND_A",
        "direction": "BUY",
        "signal_utc": sig_t + 60,
        "sl_price": 2495.0,
    }
    res = evaluate_events_ohlc([ev_gap, ev_flat], m1_df, spec, comm_rt_per_lot=7.34, max_horizon_sec=86400, risk_budget_usd=25.0)
    r_map = {r["event_id"]: r for _, r in res.iterrows()}
    assert r_map["E1"]["execution_status"] == "REJECTED_PRE_FILL_SL_BREACH"
    assert r_map["E2"]["execution_status"] == "EXECUTED"
    assert r_map["E2"]["outcome_4r"] == "TIME_CLOSE"
    assert abs(float(r_map["E2"]["r_net_open_as_sl"]) - (-1.0)) < 1e-6
    assert float(r_map["E2"]["r_net"]) > -1.0


def test_consolidation_within_candidate_and_cross_overlaps() -> None:
    df_a = pd.DataFrame(
        [
            {"event_id": "A1", "level_id": "L1", "direction": "BUY", "signal_utc": 100, "entry_utc": 100, "exit_utc": 500, "execution_status": "EXECUTED"},
            {"event_id": "A2", "level_id": "L2", "direction": "BUY", "signal_utc": 200, "entry_utc": 200, "exit_utc": 400, "execution_status": "EXECUTED"},
            {"event_id": "A3", "level_id": "L3", "direction": "BUY", "signal_utc": 600, "entry_utc": 600, "exit_utc": 900, "execution_status": "EXECUTED"},
        ]
    )
    df_b = pd.DataFrame(
        [
            {"event_id": "B1", "level_id": "PDH1", "direction": "BUY", "signal_utc": 150, "entry_utc": 150, "exit_utc": 450, "execution_status": "EXECUTED"},
        ]
    )
    ca = consolidate_within_candidate(df_a)
    cb = consolidate_within_candidate(df_b)
    assert list(ca["consolidated_selected"]) == [True, False, True]
    assert list(ca["exclusion_reason"]) == ["INCLUDED", "CONSOLIDATED_ACTIVE_EXPOSURE_OVERLAP", "INCLUDED"]
    ca2, cb2, ov = annotate_cross_candidate_overlaps(ca, cb)
    assert ov["consolidated_overlap_pairs"] == 1
    assert ov["consolidated_overlap_total_min"] == 5.0
    assert bool(ca2.loc[ca2["event_id"] == "A1", "overlaps_other_candidate"].iloc[0]) is True
    assert bool(cb2.loc[cb2["event_id"] == "B1", "overlaps_other_candidate"].iloc[0]) is True
