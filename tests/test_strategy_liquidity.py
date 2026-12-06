"""Pruebas obligatorias del Motor A: XAUUSD Liquidity Hunter (V1 Trend y V2 Free)."""

from __future__ import annotations

from datetime import datetime

from nanoliquidity.liquidity import classify_h1_structure
from nanoliquidity.models import LevelStatus, LiquidityLevel, ModalityId, SetupState, Side, StructureBias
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


def _base_m5_with_swing_high(t_base: int, swing_high: float = 3705.0, swing_low: float = 3700.0):
    # 6 velas M5 previas formando un Swing High claro en índice 2 (confirmado al cierre de índice 4)
    return [
        make_bar("XAUUSD", "M5", t_base + 0 * 300, 3702.0, 3703.0, 3701.0, 3702.5),
        make_bar("XAUUSD", "M5", t_base + 1 * 300, 3702.5, 3704.0, 3702.0, 3703.5),
        make_bar("XAUUSD", "M5", t_base + 2 * 300, 3703.5, swing_high, 3703.0, 3704.0),  # SH confirmado
        make_bar("XAUUSD", "M5", t_base + 3 * 300, 3704.0, 3704.5, 3701.5, 3702.0),
        make_bar("XAUUSD", "M5", t_base + 4 * 300, 3702.0, 3703.0, swing_low + 0.5, 3701.0),
        make_bar("XAUUSD", "M5", t_base + 5 * 300, 3701.0, 3702.0, swing_low + 0.2, 3700.5),
    ]


def _levels(t_avail: int, low_p: float = 3700.0, high_p: float = 3730.0):
    return [
        LiquidityLevel("L1", "XAUUSD", "ASIA_LOW", "LOW", low_p, t_avail, t_avail, "ASIA", "2026-12-04"),
        LiquidityLevel("H1", "XAUUSD", "PDH", "HIGH", high_p, t_avail, t_avail, "PREV", "2026-12-03"),
    ]


def test_buy_valid_and_v1_v2_comparison(temp_env):
    _, _, cfg, gw = temp_env
    eng = LiquidityHunterEngine(cfg)
    t_base = int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp())
    lvls = _levels(t_base - 3600, low_p=3700.0, high_p=3730.0)
    m5 = _base_m5_with_swing_high(t_base, swing_high=3704.8)
    h1_bull = _h1_bars("BULLISH")

    # Paso inicial: cargar historial previo sin barrido
    sigs, _, _ = eng.process_closed_bars(m5, [], h1_bull, lvls, 0.01, m5[-1].close_time)
    assert sigs == []

    # Vela 6: barrido debajo de 3700.00 (low 3698.50) sin recuperar aún (close 3699.80)
    b6 = make_bar("XAUUSD", "M5", t_base + 6 * 300, 3700.5, 3701.0, 3698.5, 3699.8)
    m5.append(b6)
    sigs, _, _ = eng.process_closed_bars(m5, [], h1_bull, lvls, 0.01, b6.close_time)
    assert len(eng.active_setups) == 1
    setup = next(iter(eng.active_setups.values()))
    assert setup.state == SetupState.WAITING_RECLAIM
    assert lvls[0].status == LevelStatus.SWEPT

    # Vela 7: recuperación M5 (close 3701.5 > 3700.0)
    b7 = make_bar("XAUUSD", "M5", t_base + 7 * 300, 3699.8, 3702.0, 3699.0, 3701.5)
    m5.append(b7)
    eng.process_closed_bars(m5, [], h1_bull, lvls, 0.01, b7.close_time)
    assert setup.state == SetupState.WAITING_MSS

    # Vela 8: MSS alcista (close 3705.2 > swing high 3704.8)
    b8 = make_bar("XAUUSD", "M5", t_base + 8 * 300, 3701.5, 3705.8, 3701.2, 3705.2)
    m5.append(b8)
    eng.process_closed_bars(m5, [], h1_bull, lvls, 0.01, b8.close_time)
    assert setup.state == SetupState.WAITING_RETEST

    # Velas M1 después de MSS: M1 retrocede a 3704.8 (toca), cierra en 3705.1 con cuerpo alcista
    m1_1 = make_bar("XAUUSD", "M1", b8.close_time + 60, 3705.2, 3705.3, 3704.9, 3705.0)
    m1_2 = make_bar("XAUUSD", "M1", b8.close_time + 120, 3704.9, 3705.4, 3704.75, 3705.3)
    sigs, _, h1_snap = eng.process_closed_bars(m5, [m1_1, m1_2], h1_bull, lvls, 0.01, m1_2.close_time)
    assert len(sigs) == 1
    sig = sigs[0]
    assert sig.direction == Side.BUY
    assert sig.sl_price == 3698.49  # 3698.50 - 1 tick

    # Verificar RR >= 4R con target 3730.0 (distancia SL ~6.81, distancia TP ~24.69 -> ~3.6R? Ajustemos TP a 3736 para >4R!)
    lvls[1].price = 3736.0
    from nanoliquidity.models import QuoteTick
    q = QuoteTick("XAUUSD", m1_2.close_time + 1, (m1_2.close_time + 1) * 1000, 3705.25, 3705.35)
    plan = evaluate_trade_plan(gw, cfg, default_xau_spec(), q, Side.BUY, sig.sl_price, lvls, 10000.0, 25.0, m1_2.close_time + 1)
    assert plan.approved is True
    assert plan.expected_rr >= 4.0

    # V1 acepta con H1 alcista, rechaza con H1 bajista/lateral/indeterminado; V2 siempre permite
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_TREND, Side.BUY, StructureBias.BULLISH)[0] is True
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_TREND, Side.BUY, StructureBias.BEARISH)[0] is False
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_TREND, Side.BUY, StructureBias.SIDEWAYS)[0] is False
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_TREND, Side.BUY, StructureBias.INDETERMINATE)[0] is False
    assert check_h1_filter(ModalityId.GOLD_LIQUIDITY_FREE, Side.BUY, StructureBias.BEARISH)[0] is True


def test_sell_valid_symmetric(temp_env):
    _, _, cfg, _ = temp_env
    eng = LiquidityHunterEngine(cfg)
    t_base = int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp())
    lvls = _levels(t_base - 3600, low_p=3660.0, high_p=3705.0)
    m5 = [
        make_bar("XAUUSD", "M5", t_base + 0 * 300, 3703.0, 3704.0, 3702.0, 3702.5),
        make_bar("XAUUSD", "M5", t_base + 1 * 300, 3702.5, 3703.0, 3701.0, 3701.5),
        make_bar("XAUUSD", "M5", t_base + 2 * 300, 3701.5, 3702.0, 3700.0, 3701.0),  # SL confirmado = 3700.0
        make_bar("XAUUSD", "M5", t_base + 3 * 300, 3701.0, 3703.0, 3700.8, 3702.5),
        make_bar("XAUUSD", "M5", t_base + 4 * 300, 3702.5, 3704.0, 3702.0, 3703.5),
        make_bar("XAUUSD", "M5", t_base + 5 * 300, 3703.5, 3704.5, 3703.0, 3704.2),
    ]
    h1_bear = _h1_bars("BEARISH")
    eng.process_closed_bars(m5, [], h1_bear, lvls, 0.01, m5[-1].close_time)

    # Barrido superior > 3705.00 + recuperación en misma vela (wick 3706.5, close 3704.5)
    b6 = make_bar("XAUUSD", "M5", t_base + 6 * 300, 3704.2, 3706.5, 3704.0, 3704.5)
    m5.append(b6)
    eng.process_closed_bars(m5, [], h1_bear, lvls, 0.01, b6.close_time)
    setup = next(iter(eng.active_setups.values()))
    assert setup.state == SetupState.WAITING_MSS

    # MSS bajista (close 3699.5 < 3700.0)
    b7 = make_bar("XAUUSD", "M5", t_base + 7 * 300, 3704.5, 3704.6, 3699.0, 3699.5)
    m5.append(b7)
    eng.process_closed_bars(m5, [], h1_bear, lvls, 0.01, b7.close_time)
    assert setup.state == SetupState.WAITING_RETEST

    # M1 toca 3700.0 y cierra bajista por debajo
    m1 = make_bar("XAUUSD", "M1", b7.close_time + 60, 3699.8, 3700.05, 3699.2, 3699.3)
    sigs, _, _ = eng.process_closed_bars(m5, [m1], h1_bear, lvls, 0.01, m1.close_time)
    assert len(sigs) == 1
    assert sigs[0].direction == Side.SELL
    assert sigs[0].sl_price == 3706.51


def test_sweep_without_reclaim_and_touch_not_sweep(temp_env):
    _, _, cfg, _ = temp_env
    eng = LiquidityHunterEngine(cfg)
    t_base = int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp())
    lvls = _levels(t_base - 3600, low_p=3700.0)
    m5 = _base_m5_with_swing_high(t_base)
    h1_bull = _h1_bars("BULLISH")
    eng.process_closed_bars(m5, [], h1_bull, lvls, 0.01, m5[-1].close_time)

    # Simple toque exacto (3700.00) NO es barrido
    b_touch = make_bar("XAUUSD", "M5", t_base + 6 * 300, 3700.5, 3701.0, 3700.0, 3700.8)
    m5.append(b_touch)
    eng.process_closed_bars(m5, [], h1_bull, lvls, 0.01, b_touch.close_time)
    assert len(eng.active_setups) == 0

    # Barrido real (3699.5) sin recuperación en las siguientes 3 velas -> expira
    for k in range(7, 11):
        bk = make_bar("XAUUSD", "M5", t_base + k * 300, 3699.9, 3700.2, 3699.2, 3699.6)
        m5.append(bk)
        eng.process_closed_bars(m5, [], h1_bull, lvls, 0.01, bk.close_time)
    setup = next(iter(eng.active_setups.values()))
    assert setup.state == SetupState.SETUP_EXPIRED
    assert setup.invalid_reason == "RECUPERACION_FUERA_DE_TIEMPO"


def test_mss_wick_only_mss_timeout_and_retest_timeout_and_extreme_break(temp_env):
    _, _, cfg, _ = temp_env
    t_base = int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp())
    h1_bull = _h1_bars("BULLISH")

    # 1) MSS solo mecha + vencimiento de 6 velas M5
    eng1 = LiquidityHunterEngine(cfg)
    lvls1 = _levels(t_base - 3600, low_p=3700.0)
    m5 = _base_m5_with_swing_high(t_base, swing_high=3705.0)
    eng1.process_closed_bars(m5, [], h1_bull, lvls1, 0.01, m5[-1].close_time)
    b6 = make_bar("XAUUSD", "M5", t_base + 6 * 300, 3700.5, 3701.0, 3699.0, 3700.8)  # sweep + reclaim
    m5.append(b6)
    eng1.process_closed_bars(m5, [], h1_bull, lvls1, 0.01, b6.close_time)
    # 6 velas donde una hace mecha 3706 pero cierra 3704.9 (NO es MSS)
    for k in range(7, 13):
        bk = make_bar("XAUUSD", "M5", t_base + k * 300, 3702.0, 3706.0, 3701.0, 3704.9)
        m5.append(bk)
        eng1.process_closed_bars(m5, [], h1_bull, lvls1, 0.01, bk.close_time)
    s1 = next(iter(eng1.active_setups.values()))
    assert s1.state == SetupState.SETUP_EXPIRED
    assert s1.invalid_reason == "MSS_FUERA_DE_TIEMPO"

    # 2) Invalidación por ruptura del extremo del barrido tras recuperación
    eng2 = LiquidityHunterEngine(cfg)
    lvls2 = _levels(t_base - 3600, low_p=3700.0)
    m5_2 = _base_m5_with_swing_high(t_base, swing_high=3705.0)
    eng2.process_closed_bars(m5_2, [], h1_bull, lvls2, 0.01, m5_2[-1].close_time)
    b6_2 = make_bar("XAUUSD", "M5", t_base + 6 * 300, 3700.5, 3701.0, 3699.0, 3700.8)
    m5_2.append(b6_2)
    eng2.process_closed_bars(m5_2, [], h1_bull, lvls2, 0.01, b6_2.close_time)
    b7_2 = make_bar("XAUUSD", "M5", t_base + 7 * 300, 3700.8, 3701.5, 3698.8, 3700.2)  # rompe 3699.0!
    m5_2.append(b7_2)
    eng2.process_closed_bars(m5_2, [], h1_bull, lvls2, 0.01, b7_2.close_time)
    s2 = next(iter(eng2.active_setups.values()))
    assert s2.state == SetupState.SETUP_INVALIDATED
    assert s2.invalid_reason == "INVALIDACION_EXTREMO_BARRIDO"

    # 3) Retroceso fuera de tiempo (> 15 min)
    eng3 = LiquidityHunterEngine(cfg)
    lvls3 = _levels(t_base - 3600, low_p=3700.0)
    m5_3 = _base_m5_with_swing_high(t_base, swing_high=3705.0)
    eng3.process_closed_bars(m5_3, [], h1_bull, lvls3, 0.01, m5_3[-1].close_time)
    b6_3 = make_bar("XAUUSD", "M5", t_base + 6 * 300, 3700.5, 3701.0, 3699.0, 3700.8)
    m5_3.append(b6_3)
    eng3.process_closed_bars(m5_3, [], h1_bull, lvls3, 0.01, b6_3.close_time)
    b7_3 = make_bar("XAUUSD", "M5", t_base + 7 * 300, 3700.8, 3706.0, 3700.5, 3705.5)  # MSS
    m5_3.append(b7_3)
    eng3.process_closed_bars(m5_3, [], h1_bull, lvls3, 0.01, b7_3.close_time)
    # Avanzar 16 minutos sin gatillo
    sigs3, _, _ = eng3.process_closed_bars(m5_3, [], h1_bull, lvls3, 0.01, b7_3.close_time + 16 * 60)
    assert sigs3 == []
    s3 = next(iter(eng3.active_setups.values()))
    assert s3.state == SetupState.SETUP_EXPIRED
    assert s3.invalid_reason == "RETROCESO_FUERA_DE_TIEMPO"


def test_intermediate_liquidity_rejects_insufficient_rr(temp_env):
    _, _, cfg, gw = temp_env
    from nanoliquidity.models import QuoteTick

    t_now = int(datetime(2026, 12, 4, 10, 0, tzinfo=UTC).timestamp())
    # Nivel intermedio a 3715 (solo ~2R con SL a 3699 y entrada a 3705) aunque exista otro nivel en 3760!
    lvls = [
        LiquidityLevel("H_NEAR", "XAUUSD", "ASIA_HIGH", "HIGH", 3715.0, t_now - 3600, t_now - 3600, "ASIA", "2026-12-04"),
        LiquidityLevel("H_FAR", "XAUUSD", "PDH", "HIGH", 3760.0, t_now - 7200, t_now - 7200, "PREV", "2026-12-03"),
    ]
    q = QuoteTick("XAUUSD", t_now, t_now * 1000, 3704.9, 3705.0)
    plan = evaluate_trade_plan(gw, cfg, default_xau_spec(), q, Side.BUY, 3699.0, lvls, 10000.0, 25.0, t_now)
    assert plan.approved is False
    assert plan.target_level is not None and plan.target_level.level_id == "H_NEAR"
    assert "RR neto insuficiente" in plan.reason
