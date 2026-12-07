"""Pruebas obligatorias del Motor B: NASDAQ Opening Range Breakout (V3)."""

from __future__ import annotations

from datetime import datetime

from nanoliquidity.models import LiquidityLevel, QuoteTick, SetupState, Side
from nanoliquidity.risk import evaluate_trade_plan
from nanoliquidity.strategy_orb import NasdaqORBEngine
from nanoliquidity.time_utils import TZ_NY, UTC
from tests.conftest import default_nas_spec, make_bar


def _build_or_m1(day_str: str, high_val: float = 27100.0, low_val: float = 27050.0, drop_idx: int | None = None):
    y, m, d = (int(x) for x in day_str.split("-"))
    start_utc = int(datetime(y, m, d, 9, 30, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    bars = []
    for i in range(15):
        if drop_idx is not None and i == drop_idx:
            continue
        hi = high_val if i == 5 else high_val - 5.0
        lo = low_val if i == 10 else low_val + 5.0
        bars.append(make_bar("NAS100", "M1", start_utc + i * 60, 27075.0, hi, lo, 27080.0))
    return start_utc, bars


def test_orb_valid_breakout_buy_and_sell_plus_dst(temp_env):
    _, _, cfg, gw = temp_env
    # Probar tanto en invierno EST (2026-12-04) como en verano EDT (2026-07-15)
    for day_str in ("2026-12-04", "2026-07-15"):
        eng = NasdaqORBEngine(cfg)
        start_utc, m1_or = _build_or_m1(day_str, 27100.0, 27050.0)
        or_end = start_utc + 15 * 60
        lvls = [
            LiquidityLevel("NAS_H", "NAS100", "PDH", "HIGH", 27220.0, start_utc - 3600, start_utc - 3600, "PREV", day_str),
            LiquidityLevel("NAS_L", "NAS100", "PDL", "LOW", 26900.0, start_utc - 3600, start_utc - 3600, "PREV", day_str),
        ]

        # Vela M5 09:45-09:50 rompe OR High (cierre 27110 > 27100)
        m5_bo = make_bar("NAS100", "M5", or_end, 27095.0, 27112.0, 27094.0, 27110.0)
        or_st, sigs, _ = eng.process_closed_bars([m5_bo], m1_or, lvls, 0.1, m5_bo.close_time)
        assert or_st.status == "COMPLETE"
        assert sigs == []

        # Retesteo M1 obligatorio dentro de 15 min: toca 27098.0 (extremo retesteo) y cierra alcista > 27100
        m1_ret = make_bar("NAS100", "M1", m5_bo.close_time + 120, 27100.2, 27104.0, 27098.0, 27103.5)
        or_st, sigs, _ = eng.process_closed_bars([m5_bo], m1_or + [m1_ret], lvls, 0.1, m1_ret.close_time)
        assert len(sigs) == 1
        assert sigs[0].direction == Side.BUY
        assert sigs[0].sl_price == 27097.9  # 27098.0 - 1 tick

        q = QuoteTick("NAS100", m1_ret.close_time + 1, (m1_ret.close_time + 1) * 1000, 27103.5, 27104.0)
        plan = evaluate_trade_plan(gw, cfg, default_nas_spec(), q, Side.BUY, sigs[0].sl_price, lvls, 10000.0, 25.0, m1_ret.close_time + 1)
        assert plan.approved is True
        assert plan.expected_rr >= 4.0

    # Probar SELL simétrico
    eng_sell = NasdaqORBEngine(cfg)
    start_utc, m1_or = _build_or_m1("2026-12-04", 27100.0, 27050.0)
    or_end = start_utc + 15 * 60
    lvls_sell = [LiquidityLevel("NAS_L", "NAS100", "PDL", "LOW", 26900.0, start_utc - 3600, start_utc - 3600, "PREV", "2026-12-04")]
    m5_bo_s = make_bar("NAS100", "M5", or_end, 27055.0, 27056.0, 27042.0, 27045.0)
    eng_sell.process_closed_bars([m5_bo_s], m1_or, lvls_sell, 0.1, m5_bo_s.close_time)
    m1_ret_s = make_bar("NAS100", "M1", m5_bo_s.close_time + 60, 27049.0, 27052.0, 27046.0, 27047.0)
    _, sigs_s, _ = eng_sell.process_closed_bars([m5_bo_s], m1_or + [m1_ret_s], lvls_sell, 0.1, m1_ret_s.close_time)
    assert len(sigs_s) == 1
    assert sigs_s[0].direction == Side.SELL
    assert sigs_s[0].sl_price == 27052.1


def test_orb_incomplete_holiday_false_breakout_timeouts_and_after_11(temp_env):
    _, _, cfg, _ = temp_env

    # 1) Rango incompleto (falta 1 vela M1 en 09:30-09:45)
    eng1 = NasdaqORBEngine(cfg)
    start_utc, m1_inc = _build_or_m1("2026-12-04", drop_idx=7)
    st1, sigs1, _ = eng1.process_closed_bars([], m1_inc, [], 0.1, start_utc + 20 * 60)
    assert st1.status == "INCOMPLETE_DATA"
    assert st1.integrity_ok is False
    assert sigs1 == []

    # 2) Feriado estadounidense (Thanksgiving 2026-11-26)
    eng2 = NasdaqORBEngine(cfg)
    start_hol, m1_hol = _build_or_m1("2026-11-26")
    st2, sigs2, _ = eng2.process_closed_bars([], m1_hol, [], 0.1, start_hol + 20 * 60)
    assert st2.status == "INVALID_HOLIDAY"
    assert sigs2 == []

    # 3) Falso rompimiento (M5 cierra de regreso dentro del rango)
    eng3 = NasdaqORBEngine(cfg)
    start_ok, m1_ok = _build_or_m1("2026-12-04", 27100.0, 27050.0)
    or_end = start_ok + 15 * 60
    b1 = make_bar("NAS100", "M5", or_end, 27095.0, 27112.0, 27094.0, 27110.0)
    eng3.process_closed_bars([b1], m1_ok, [], 0.1, b1.close_time)
    b2 = make_bar("NAS100", "M5", or_end + 300, 27110.0, 27111.0, 27090.0, 27095.0)
    eng3.process_closed_bars([b1, b2], m1_ok, [], 0.1, b2.close_time)
    s3 = next(iter(eng3.active_setups.values()))
    assert s3.state == SetupState.SETUP_INVALIDATED
    assert s3.invalid_reason == "FALSO_ROMPIMIENTO_CIERRE_DENTRO_RANGO"

    # 4) Rompimiento sin retesteo (expira a los 15 min)
    eng4 = NasdaqORBEngine(cfg)
    eng4.process_closed_bars([b1], m1_ok, [], 0.1, b1.close_time)
    eng4.process_closed_bars([b1], m1_ok, [], 0.1, b1.close_time + 16 * 60)
    s4 = next(iter(eng4.active_setups.values()))
    assert s4.state == SetupState.SETUP_EXPIRED
    assert s4.invalid_reason == "RETESTEO_FUERA_DE_TIEMPO"

    # 5) Ventana V1.2 extendida hasta 16:00 NY: 11:05 NY permanece activa; después de 16:00 NY cierra
    after_11 = int(datetime(2026, 12, 4, 11, 5, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    b_midday = make_bar("NAS100", "M5", after_11 - 300, 27095.0, 27120.0, 27094.0, 27118.0)
    st5, _, _ = eng4.process_closed_bars([b1, b_midday], m1_ok, [], 0.1, after_11)
    assert st5.status == "COMPLETE"

    after_16 = int(datetime(2026, 12, 4, 16, 5, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    b_late = make_bar("NAS100", "M5", after_16 - 300, 27095.0, 27120.0, 27094.0, 27118.0)
    st6, sigs6, _ = eng4.process_closed_bars([b1, b_midday, b_late], m1_ok, [], 0.1, after_16)
    assert st6.status == "WINDOW_CLOSED"
    assert sigs6 == []
