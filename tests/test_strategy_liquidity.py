"""Pruebas obligatorias V1.1 del Motor A: XAUUSD Liquidity Hunter (V1 Trend y V2 Free)."""

from __future__ import annotations

from datetime import datetime

from nanoliquidity.liquidity import classify_h1_structure, evaluate_causal_sweep
from nanoliquidity.models import LevelStatus, LiquidityLevel, ModalityId, QuoteTick, RejectionCode, SetupState, Side, StructureBias
from nanoliquidity.risk import evaluate_trade_plan
from nanoliquidity.strategy_liquidity import LiquidityHunterEngine, check_h1_filter
from nanoliquidity.time_utils import UTC
from tests.conftest import default_xau_spec, make_bar


def _h1_bars(bias: str):
    t0 = int(datetime(2026, 12, 3, 0, 0, tzinfo=UTC).timestamp())
    if bias == "BULLISH":
        seq = [
            (3700, 3702, 3698, 3701), (3701, 3702, 3696, 3697), (3697, 3698, 3690, 3692),  # SL1=3690
            (3692, 3700, 3691, 3699), (3699, 3704, 3698, 3703), (3703, 3710, 3702, 3708),  # SH1=3710
            (3708, 3709, 3704, 3705), (3705, 3706, 3700, 3701), (3701, 3702, 3695, 3696),  # SL2=3695
            (3696, 3705, 3696, 3704), (3704, 3712, 3703, 3711), (3711, 3720, 3710, 3718),  # SH2=3720
            (3718, 3718, 3712, 3714), (3714, 3715, 3710, 3712),
        ]
    elif bias == "BEARISH":
        seq = [
            (3720, 3722, 3718, 3719), (3719, 3724, 3718, 3723), (3723, 3730, 3722, 3728),  # SH1=3730
            (3728, 3728, 3720, 3721), (3721, 3722, 3716, 3717), (3717, 3718, 3710, 3712),  # SL1=3710
            (3712, 3716, 3711, 3715), (3715, 3720, 3714, 3719), (3719, 3725, 3718, 3722),  # SH2=3725
            (3722, 3723, 3714, 3715), (3715, 3716, 3708, 3709), (3709, 3710, 3700, 3702),  # SL2=3700
            (3702, 3705, 3701, 3704), (3704, 3706, 3701, 3703),
        ]
    elif bias == "SIDEWAYS":
        seq = [
            (3700, 3702, 3698, 3701), (3701, 3702, 3696, 3697), (3697, 3698, 3690, 3692),  # SL1=3690
            (3692, 3700, 3691, 3699), (3699, 3704, 3698, 3703), (3703, 3720, 3702, 3718),  # SH1=3720
            (3718, 3719, 3710, 3712), (3712, 3713, 3705, 3706), (3706, 3707, 3695, 3696),  # SL2=3695 (HL)
            (3696, 3705, 3696, 3704), (3704, 3710, 3703, 3709), (3709, 3715, 3708, 3712),  # SH2=3715 (LH)
            (3712, 3713, 3708, 3710), (3710, 3711, 3706, 3708),
        ]
    else:  # INDETERMINATE
        seq = [(3700, 3702, 3698, 3701), (3701, 3703, 3699, 3702)]
    return [make_bar("XAUUSD", "H1", t0 + i * 3600, *p) for i, p in enumerate(seq)]


def _base_m5(t_base: int, swing_low: float = 3700.0):
    return [
        make_bar("XAUUSD", "M5", t_base + 0 * 300, 3702.0, 3703.0, 3701.0, 3702.5),
        make_bar("XAUUSD", "M5", t_base + 1 * 300, 3702.5, 3704.0, 3702.0, 3703.5),
        make_bar("XAUUSD", "M5", t_base + 2 * 300, 3703.5, 3704.5, 3703.0, 3704.0),
        make_bar("XAUUSD", "M5", t_base + 3 * 300, 3704.0, 3704.2, 3701.5, 3702.0),
        make_bar("XAUUSD", "M5", t_base + 4 * 300, 3702.0, 3703.0, swing_low + 0.5, 3701.0),
        make_bar("XAUUSD", "M5", t_base + 5 * 300, 3701.0, 3702.0, swing_low + 0.2, 3700.5),
    ]


def _levels(t_avail: int, low_p: float = 3700.0, high_p: float = 3760.0):
    return [
        LiquidityLevel("L1", "XAUUSD", "ASIA_LOW", "LOW", low_p, t_avail, t_avail, "ASIA", "2026-12-04"),
        LiquidityLevel("H1", "XAUUSD", "PDH", "HIGH", high_p, t_avail, t_avail, "PREV", "2026-12-03"),
    ]


def _m1_bullish_2_2_sequence(t_start: int, piv_high: float = 3702.5):
    """6 velas M1 creando un pivote HIGH 2+2 en piv_high seguido de una ruptura M1 confirmada al cierre."""
    return [
        make_bar("XAUUSD", "M1", t_start + 0 * 60, 3700.6, 3701.2, 3700.2, 3701.0),
        make_bar("XAUUSD", "M1", t_start + 1 * 60, 3701.0, 3701.8, 3700.8, 3701.6),
        make_bar("XAUUSD", "M1", t_start + 2 * 60, 3701.6, piv_high, 3701.4, 3702.0),  # Centro Swing High = 3702.5
        make_bar("XAUUSD", "M1", t_start + 3 * 60, 3702.0, 3702.2, 3701.1, 3701.3),
        make_bar("XAUUSD", "M1", t_start + 4 * 60, 3701.3, 3701.9, 3701.0, 3701.7),  # Aquí confirma piv_high (2+2)
        make_bar("XAUUSD", "M1", t_start + 5 * 60, 3701.7, 3703.2, 3701.6, 3703.0),  # Cierre rompe 3702.5 -> Señal BUY V1.1
    ]


def test_buy_valid_v12_m1_sweep_reclaim_confirm_and_fixed_4r_tp(temp_env):
    _, _, cfg, gw = temp_env
    eng = LiquidityHunterEngine(cfg)
    t_base = int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp())
    lvls = _levels(t_base - 3600, low_p=3700.0, high_p=3780.0)
    m5 = _base_m5(t_base)
    h1_bull = _h1_bars("BULLISH")
    m1_pre = [make_bar("XAUUSD", "M1", t_base + 5 * 300 + k * 60, 3701.0, 3702.0, 3700.5, 3701.2) for k in range(5)]

    sigs, _, _ = eng.process_closed_bars(m5, m1_pre, h1_bull, lvls, 0.01, m1_pre[-1].close_time)
    assert sigs == []

    # Vela M1 1: barrido causal debajo de 3700.00 (low 3698.50) sin recuperar aún (close 3699.80)
    t_sw = m1_pre[-1].close_time
    b_sw = make_bar("XAUUSD", "M1", t_sw, 3700.5, 3701.0, 3698.5, 3699.8)
    m1 = m1_pre + [b_sw]
    sigs, _, _ = eng.process_closed_bars(m5, m1, h1_bull, lvls, 0.01, b_sw.close_time)
    assert len(eng.active_setups) == 1
    setup = next(iter(eng.active_setups.values()))
    assert setup.state == SetupState.WAITING_RECLAIM
    assert setup.setup_type == "LIQUIDITY_SWEEP"
    assert lvls[0].status == LevelStatus.SWEPT

    # Vela M1 2: recuperación M1 (close 3701.2 > 3700.0, high 3702.5) -> espera ruptura alcista <= 3 velas
    b_rec = make_bar("XAUUSD", "M1", t_sw + 60, 3699.8, 3702.5, 3699.0, 3701.2)
    m1.append(b_rec)
    eng.process_closed_bars(m5, m1, h1_bull, lvls, 0.01, b_rec.close_time)
    assert setup.state == SetupState.WAITING_CONFIRMATION

    # Vela M1 3: cierre direccional alcista rompiendo reclaim.high (3702.5) -> Señal BUY V1.2
    b_conf = make_bar("XAUUSD", "M1", t_sw + 120, 3701.2, 3703.4, 3701.0, 3703.0)
    m1.append(b_conf)
    sigs, _, _ = eng.process_closed_bars(m5, m1, h1_bull, lvls, 0.01, b_conf.close_time)
    assert len(sigs) == 1
    sig = sigs[0]
    assert sig.direction == Side.BUY
    assert sig.setup_type == "LIQUIDITY_SWEEP"
    assert sig.sl_price == 3698.49  # 3698.50 - 1 tick
    assert sig.mss_level == 3702.5
    assert lvls[0].status == LevelStatus.CONSUMED  # Consumido tras confirmar

    # Validar plan: aunque H1 target está en 3780 (~17R), el TP operativo V1.2 queda fijado en ~4.0R neto
    q = QuoteTick("XAUUSD", b_conf.close_time + 1, (b_conf.close_time + 1) * 1000, 3702.95, 3703.05)
    plan = evaluate_trade_plan(gw, cfg, default_xau_spec(), q, Side.BUY, sig.sl_price, lvls, 10000.0, 25.0, b_conf.close_time + 1)
    assert plan.approved is True
    assert plan.tp_method == "FIXED_4R"
    assert 4.0 <= plan.expected_rr <= 4.15
    assert plan.available_liquidity_rr > 10.0
    assert plan.tp_price < 3730.0

    # V1 acepta con H1 alcista, rechaza con H1 bajista/lateral/indeterminado; V2 siempre permite
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_TREND, Side.BUY, StructureBias.BULLISH)[0] is True
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_TREND, Side.BUY, StructureBias.BEARISH)[0] is False
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_TREND, Side.BUY, StructureBias.SIDEWAYS)[0] is False
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_TREND, Side.BUY, StructureBias.INDETERMINATE)[0] is False
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_FREE, Side.BUY, StructureBias.BEARISH)[0] is True


def test_sell_valid_symmetric_with_ask_spread_sl(temp_env):
    _, _, cfg, _ = temp_env
    eng = LiquidityHunterEngine(cfg)
    t_base = int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp())
    lvls = _levels(t_base - 3600, low_p=3650.0, high_p=3705.0)
    m5 = [
        make_bar("XAUUSD", "M5", t_base + 0 * 300, 3703.0, 3704.0, 3702.0, 3702.5),
        make_bar("XAUUSD", "M5", t_base + 1 * 300, 3702.5, 3703.0, 3701.0, 3701.5),
        make_bar("XAUUSD", "M5", t_base + 2 * 300, 3701.5, 3702.0, 3700.0, 3701.0),
        make_bar("XAUUSD", "M5", t_base + 3 * 300, 3701.0, 3703.0, 3700.8, 3702.5),
        make_bar("XAUUSD", "M5", t_base + 4 * 300, 3702.5, 3704.0, 3702.0, 3703.5),
        make_bar("XAUUSD", "M5", t_base + 5 * 300, 3703.5, 3704.5, 3703.0, 3704.2),
    ]
    h1_bear = _h1_bars("BEARISH")
    m1 = [make_bar("XAUUSD", "M1", t_base + 5 * 300 + k * 60, 3703.5, 3704.5, 3703.2, 3704.2) for k in range(5)]
    eng.process_closed_bars(m5, m1, h1_bear, lvls, 0.01, m1[-1].close_time)

    # Barrido superior > 3705.00 + recuperación en misma vela M1 (wick 3706.5, low 3704.0, close 3704.5)
    t_sw = m1[-1].close_time
    b_sw = make_bar("XAUUSD", "M1", t_sw, 3704.2, 3706.5, 3704.0, 3704.5)
    m1.append(b_sw)
    eng.process_closed_bars(m5, m1, h1_bear, lvls, 0.01, b_sw.close_time)
    setup = next(iter(eng.active_setups.values()))
    assert setup.state == SetupState.WAITING_CONFIRMATION

    # Vela M1 siguiente cierra bajista rompiendo reclaim.low (3704.0)
    b_conf = make_bar("XAUUSD", "M1", t_sw + 60, 3704.5, 3704.7, 3703.1, 3703.4)
    m1.append(b_conf)
    sigs, _, _ = eng.process_closed_bars(m5, m1, h1_bear, lvls, 0.01, b_conf.close_time, observed_spread_px=0.20)
    assert len(sigs) == 1
    assert sigs[0].direction == Side.SELL
    # SELL incorpora spread Ask (0.20) + buffer (0.01) encima del sweep_extreme Bid (3706.50) = 3706.71
    assert sigs[0].sl_price == 3706.71
    assert sigs[0].sl_audit["basis"] == "ASK_SPREAD_PLUS_BUFFER"


def test_causal_cross_touch_already_beyond_and_timeouts(temp_env):
    _, _, cfg, _ = temp_env
    t_base = int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp())
    h1_bull = _h1_bars("BULLISH")

    # 1) Cruce causal: touch exacto no barre; barra ya debajo (ALREADY_BEYOND) se descarta y consume
    lvl = LiquidityLevel("L_C", "XAUUSD", "ASIA_LOW", "LOW", 3700.0, t_base, t_base, "ASIA", "2026-12-04")
    b_prev_valid = make_bar("XAUUSD", "M1", t_base + 60, 3701.0, 3702.0, 3700.5, 3701.2)
    b_touch = make_bar("XAUUSD", "M1", t_base + 120, 3701.2, 3701.5, 3700.0, 3700.8)
    assert evaluate_causal_sweep(lvl, b_touch, b_prev_valid, 0.01).cross_kind == "TOUCH_ONLY"

    b_already = make_bar("XAUUSD", "M1", t_base + 180, 3698.0, 3698.5, 3696.0, 3697.0)
    b_prev_below = make_bar("XAUUSD", "M1", t_base + 120, 3699.0, 3699.5, 3698.0, 3698.5)
    ev_ab = evaluate_causal_sweep(lvl, b_already, b_prev_below, 0.01)
    assert ev_ab.is_cross is False and ev_ab.cross_kind == "ALREADY_BEYOND"

    # 2) Barrido real M1 sin reclaim en 3 velas M1 -> RECLAIM_TIMEOUT
    eng1 = LiquidityHunterEngine(cfg)
    lvls1 = _levels(t_base - 3600, low_p=3700.0)
    m5_1 = _base_m5(t_base)
    m1_1 = [make_bar("XAUUSD", "M1", t_base + 5 * 300 + k * 60, 3701.0, 3702.0, 3700.5, 3701.2) for k in range(5)]
    eng1.process_closed_bars(m5_1, m1_1, h1_bull, lvls1, 0.01, m1_1[-1].close_time)
    t_s = m1_1[-1].close_time
    m1_1.append(make_bar("XAUUSD", "M1", t_s, 3700.5, 3700.8, 3699.2, 3699.6))
    eng1.process_closed_bars(m5_1, m1_1, h1_bull, lvls1, 0.01, t_s + 60)
    for k in range(1, 5):
        bk = make_bar("XAUUSD", "M1", t_s + k * 60, 3699.6, 3699.9, 3699.2, 3699.5)
        m1_1.append(bk)
        eng1.process_closed_bars(m5_1, m1_1, h1_bull, lvls1, 0.01, bk.close_time)
    s1 = next(iter(eng1.active_setups.values()))
    assert s1.state == SetupState.SETUP_EXPIRED
    assert s1.rejection_code == RejectionCode.RECLAIM_TIMEOUT.value
    assert lvls1[0].status == LevelStatus.CONSUMED

    # 3) Sin confirmación M1 en 3 velas M1 tras reclaim -> CONFIRMATION_TIMEOUT
    eng2 = LiquidityHunterEngine(cfg)
    lvls2 = _levels(t_base - 3600, low_p=3700.0)
    m1_2 = [make_bar("XAUUSD", "M1", t_base + 5 * 300 + k * 60, 3701.0, 3702.0, 3700.5, 3701.2) for k in range(5)]
    eng2.process_closed_bars(m5_1, m1_2, h1_bull, lvls2, 0.01, m1_2[-1].close_time)
    t_s2 = m1_2[-1].close_time
    m1_2.append(make_bar("XAUUSD", "M1", t_s2, 3700.5, 3702.0, 3699.0, 3700.8))  # sweep + reclaim
    eng2.process_closed_bars(m5_1, m1_2, h1_bull, lvls2, 0.01, t_s2 + 60)
    for k in range(1, 4):
        bk = make_bar("XAUUSD", "M1", t_s2 + k * 60, 3700.8, 3701.5, 3700.2, 3701.0)
        m1_2.append(bk)
        eng2.process_closed_bars(m5_1, m1_2, h1_bull, lvls2, 0.01, bk.close_time)
    s2 = next(iter(eng2.active_setups.values()))
    assert s2.state == SetupState.SETUP_EXPIRED
    assert s2.rejection_code == RejectionCode.CONFIRMATION_TIMEOUT.value

    # 4) Ruptura de extremo del barrido después del reclaim -> SETUP_EXTREME_INVALIDATED
    eng3 = LiquidityHunterEngine(cfg)
    lvls3 = _levels(t_base - 3600, low_p=3700.0)
    m1_3 = [make_bar("XAUUSD", "M1", t_base + 5 * 300 + k * 60, 3701.0, 3702.0, 3700.5, 3701.2) for k in range(5)]
    eng3.process_closed_bars(m5_1, m1_3, h1_bull, lvls3, 0.01, m1_3[-1].close_time)
    t_s3 = m1_3[-1].close_time
    m1_3.append(make_bar("XAUUSD", "M1", t_s3, 3700.5, 3701.5, 3699.0, 3700.8))
    eng3.process_closed_bars(m5_1, m1_3, h1_bull, lvls3, 0.01, t_s3 + 60)
    m1_3.append(make_bar("XAUUSD", "M1", t_s3 + 60, 3700.8, 3701.5, 3698.8, 3700.2))
    eng3.process_closed_bars(m5_1, m1_3, h1_bull, lvls3, 0.01, t_s3 + 120)
    s3 = next(iter(eng3.active_setups.values()))
    assert s3.state == SetupState.SETUP_INVALIDATED
    assert s3.rejection_code in (RejectionCode.SETUP_EXTREME_INVALIDATED.value, RejectionCode.SWEEP_EXTREME_INVALIDATED.value)


def test_intermediate_liquidity_rejects_insufficient_space(temp_env):
    _, _, cfg, gw = temp_env
    t_now = int(datetime(2026, 12, 4, 10, 0, tzinfo=UTC).timestamp())
    lvls = [
        LiquidityLevel("H_NEAR", "XAUUSD", "ASIA_HIGH", "HIGH", 3715.0, t_now - 3600, t_now - 3600, "ASIA", "2026-12-04"),
        LiquidityLevel("H_FAR", "XAUUSD", "PDH", "HIGH", 3760.0, t_now - 7200, t_now - 7200, "PREV", "2026-12-03"),
    ]
    q = QuoteTick("XAUUSD", t_now, t_now * 1000, 3704.9, 3705.0)
    plan = evaluate_trade_plan(gw, cfg, default_xau_spec(), q, Side.BUY, 3699.0, lvls, 10000.0, 25.0, t_now)
    assert plan.approved is False
    assert plan.target_level is not None and plan.target_level.level_id == "H_NEAR"
    assert plan.rejection_code in (RejectionCode.INSUFFICIENT_TARGET_SPACE.value, RejectionCode.RR_BELOW_4.value)
    assert plan.available_liquidity_rr < 4.0
