"""Suite integral V1.3 Experimental — SMC / ICT Structural Trading (XAUUSD y NAS100)."""

from __future__ import annotations

import copy
import io
import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from nanoliquidity.accounting import AccountingService
from nanoliquidity.backtest import (
    BacktestRunConfig,
    BacktestRunner,
    BacktestStore,
    export_backtest_data,
    load_backtest_report,
)
from nanoliquidity.chart_export import build_visual_audit_zip
from nanoliquidity.clock import VirtualClock
from nanoliquidity.config import load_config, save_config_atomic
from nanoliquidity.dashboard_api import create_app, hash_password
from nanoliquidity.db import Database
from nanoliquidity.engine import NanoLiquidityEngine
from nanoliquidity.history_downloader import HistoryWarehouse
from nanoliquidity.liquidity import compute_sessions_and_liquidity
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
    ZoneStatus,
)
from nanoliquidity.parity import ChronologicalEventPlanner
from nanoliquidity.risk import (
    RiskBudgetManager,
    evaluate_smc_trade_plan,
    evaluate_trade_plan,
    select_smc_structural_target,
)
from nanoliquidity.smc_core import (
    DealingRange,
    FairValueGap,
    OrderBlock,
    analyze_smc_structure,
    build_causal_h4_bars,
    compute_causal_atr,
    compute_dealing_range,
    detect_fvgs_in_bars,
    detect_order_block_for_break,
    evaluate_displacement,
    update_zone_lifecycle,
)
from nanoliquidity.strategy_smc import SMCStrategyEngine, check_smc_trading_window
from nanoliquidity.time_utils import TIMEFRAME_SECONDS, TZ_NY, UTC
from nanoliquidity.virtual_broker import VirtualBrokerConfig, VirtualBrokerGateway
from tests.conftest import ROOT_DIR, default_nas_spec, default_xau_spec, make_bar
from tests.test_backtest_and_parity import _write_bars_to_warehouse


def _smc_cfg(tmp_path: Path, *, enabled_mods: list[str] | None = None) -> tuple[Path, dict]:
    """Construye configuración V1.3 aislada en tmp_path con SMC habilitado y V1.2 opcional."""
    _base_cfg = ROOT_DIR / ("config.json" if (ROOT_DIR / "config.json").exists() else "config.example.json")
    cfg = copy.deepcopy(load_config(_base_cfg))
    cfg["operational_mode"] = "MONITOR_ONLY"
    cfg["db_path"] = str(tmp_path / "v13_test.sqlite3")
    cfg["history_dir"] = str(tmp_path / "history")
    all_mods = list(cfg["modalities"].keys())
    if enabled_mods is not None:
        for mk in all_mods:
            cfg["modalities"][mk]["enabled"] = mk in enabled_mods
    cfg_path = tmp_path / "config_v13.json"
    save_config_atomic(cfg_path, cfg)
    return cfg_path, cfg


def _make_trend_h1_bars(symbol: str, start_utc: int, direction: str, count: int = 36) -> list[Bar]:
    """Genera velas H1 con estructura clara alcista (HH/HL + BOS BUY) o bajista (LL/LH + BOS SELL)."""
    bars: list[Bar] = []
    # Base oscilante para producir al menos 2 Swing Highs y 2 Swing Lows confirmados + ruptura final
    base = 3000.0 if symbol == "XAUUSD" else 20000.0
    step = 2.0 if symbol == "XAUUSD" else 15.0
    if direction == "BUY":
        # Patrón de 6 velas por impulso: sube, hace SH, retrocede HL, rompe HH (BOS BUY)
        offsets = [
            (0, 1.5, -0.5, 1.0), (1, 2.8, 0.5, 2.2), (2, 4.2, 1.8, 3.8),  # SH en i=2 (4.2)
            (3, 3.6, 1.6, 2.0), (4, 2.5, 1.0, 1.4), (5, 2.8, 1.2, 2.4),  # SL (HL) en i=4 (1.0)
            (6, 4.0, 2.0, 3.6), (7, 6.2, 3.4, 5.8), (8, 5.5, 3.2, 3.6),  # SH (HH) en i=7 (6.2) & BOS
            (9, 4.4, 2.6, 3.0), (10, 4.8, 2.8, 4.4), (11, 7.5, 4.2, 7.2), # BOS fuerte en i=11
        ]
        for idx in range(count):
            cy, k = divmod(idx, 12)
            o_d, h_d, l_d, c_d = offsets[k]
            drift = cy * 4.0 * step
            bars.append(
                make_bar(
                    symbol, "H1", start_utc + idx * 3600,
                    base + drift + o_d * step,
                    base + drift + h_d * step,
                    base + drift + l_d * step,
                    base + drift + c_d * step,
                )
            )
    else:
        offsets = [
            (0, 0.5, -1.5, -1.0), (-1, -0.5, -2.8, -2.2), (-2, -1.8, -4.2, -3.8),  # SL en i=2
            (-3, -1.6, -3.6, -2.0), (-1.4, -1.0, -2.5, -1.5), (-2.4, -1.2, -2.8, -2.5),  # SH (LH)
            (-3.6, -2.0, -4.0, -3.8), (-5.8, -3.4, -6.2, -5.8), (-3.6, -3.2, -5.5, -3.6),
            (-3.0, -2.6, -4.4, -3.2), (-4.4, -2.8, -4.8, -4.5), (-7.2, -4.2, -7.5, -7.2),
        ]
        for idx in range(count):
            cy, k = divmod(idx, 12)
            o_d, h_d, l_d, c_d = offsets[k]
            drift = -cy * 4.0 * step
            o = base + drift + o_d * step
            c = base + drift + c_d * step
            hi = max(o, c) + abs(step) * 0.6
            lo = min(o, c) - abs(step) * 0.6
            bars.append(make_bar(symbol, "H1", start_utc + idx * 3600, o, hi, lo, c))
    return bars


def _build_m5_warmup(symbol: str, start_utc: int, count: int, base: float, tick: float) -> list[Bar]:
    """Genera velas M5 tranquilas para estabilizar ATR(14) antes de los eventos SMC."""
    bars = []
    amp = 100 * tick  # XAU=1.00, NAS=10.0
    for i in range(count):
        t = start_utc + i * 300
        if i % 2 == 0:
            bars.append(make_bar(symbol, "M5", t, base, base + amp, base - 0.3 * amp, base + 0.5 * amp))
        else:
            bars.append(make_bar(symbol, "M5", t, base + 0.5 * amp, base + 0.8 * amp, base - 0.5 * amp, base))
    return bars


# ---------------------------------------------------------------------------
# 1 & 2. FVG alcista/bajista causal y bloqueo antes de cierre de vela 3
# ---------------------------------------------------------------------------
def test_smc_fvg_bullish_bearish_and_causal_candle3_blocking():
    t0 = int(datetime(2026, 11, 20, 14, 0, tzinfo=UTC).timestamp())
    warmup = _build_m5_warmup("XAUUSD", t0, 15, 3000.0, 0.01)
    lt = warmup[-1].open_time

    # Secuencia alcista FVG: b1.high=3002.0, b2 impulso fuerte, b3.low=3005.0 -> FVG [3002.0, 3005.0]
    b1 = make_bar("XAUUSD", "M5", lt + 300, 3000.5, 3002.0, 3000.0, 3001.5)
    b2 = make_bar("XAUUSD", "M5", lt + 600, 3001.5, 3009.5, 3001.2, 3008.8)
    b3 = make_bar("XAUUSD", "M5", lt + 900, 3008.8, 3011.0, 3005.0, 3010.2)
    bars_bull = warmup + [b1, b2, b3]

    # Antes del cierre de la 3ra vela, ese FVG NO existe causalmente
    fvgs_early = detect_fvgs_in_bars(bars_bull, "XAUUSD", "M5", b3.close_time - 1, tick_size=0.01)
    assert not any(f.zone_low == 3002.0 and f.zone_high == 3005.0 for f in fvgs_early)

    fvgs_ok = detect_fvgs_in_bars(bars_bull, "XAUUSD", "M5", b3.close_time, tick_size=0.01)
    bull_fvg = [f for f in fvgs_ok if f.direction == "BUY" and f.available_from_utc == b3.close_time]
    assert len(bull_fvg) == 1
    assert bull_fvg[0].zone_low == 3002.0
    assert bull_fvg[0].zone_high == 3005.0
    assert bull_fvg[0].midpoint == 3003.5
    assert bull_fvg[0].formed_at_utc == b1.close_time

    # Secuencia bajista FVG simétrica: b1.low=2998.0, b3.high=2995.0 -> FVG [2995.0, 2998.0]
    s1 = make_bar("XAUUSD", "M5", lt + 300, 2999.5, 3000.0, 2998.0, 2998.5)
    s2 = make_bar("XAUUSD", "M5", lt + 600, 2998.5, 2998.8, 2990.5, 2991.2)
    s3 = make_bar("XAUUSD", "M5", lt + 900, 2991.2, 2995.0, 2989.0, 2989.8)
    bars_bear = warmup + [s1, s2, s3]

    assert not any(f.available_from_utc == s3.close_time for f in detect_fvgs_in_bars(bars_bear, "XAUUSD", "M5", s3.close_time - 1))
    bear_fvgs = [f for f in detect_fvgs_in_bars(bars_bear, "XAUUSD", "M5", s3.close_time) if f.direction == "SELL" and f.available_from_utc == s3.close_time]
    assert len(bear_fvgs) == 1
    assert bear_fvgs[0].zone_low == 2995.0
    assert bear_fvgs[0].zone_high == 2998.0
    assert bear_fvgs[0].midpoint == 2996.5


# ---------------------------------------------------------------------------
# 3. Order Block alcista y bajista (cuerpo + mechas + disponibilidad diferida)
# ---------------------------------------------------------------------------
def test_smc_order_block_body_wick_and_deferred_availability():
    t0 = int(datetime(2026, 11, 20, 14, 0, tzinfo=UTC).timestamp())
    bars = [
        make_bar("NAS100", "M5", t0, 20000.0, 20015.0, 19995.0, 20010.0),
        make_bar("NAS100", "M5", t0 + 300, 20010.0, 20014.0, 19982.0, 19990.0),  # última vela bajista (OB BUY)
        make_bar("NAS100", "M5", t0 + 600, 19990.0, 20060.0, 19989.0, 20055.0),  # vela ruptura con desplazamiento
    ]
    ob_buy = detect_order_block_for_break(
        bars, bars[2].open_time, "BUY", "NAS100", "M5", "BOS:1", 2.1,
        available_from_utc=bars[2].close_time,
    )
    assert ob_buy is not None
    assert ob_buy.zone_low == 19990.0 and ob_buy.zone_high == 20010.0  # cuerpo
    assert ob_buy.wick_low == 19982.0 and ob_buy.wick_high == 20014.0  # mecha completa
    assert ob_buy.midpoint == 20000.0
    assert ob_buy.available_from_utc == bars[2].close_time
    # Antes de confirmar ruptura/desplazamiento, su ciclo debe quedar FORMING
    update_zone_lifecycle(ob_buy, bars, bars[2].close_time - 1, tick_size=0.1)
    assert ob_buy.status == ZoneStatus.FORMING
    update_zone_lifecycle(ob_buy, bars, bars[2].close_time, tick_size=0.1)
    assert ob_buy.status == ZoneStatus.AVAILABLE

    # Simétrico SELL (última vela alcista previa a impulso bajista)
    bars_sell = [
        make_bar("NAS100", "M5", t0, 20050.0, 20055.0, 20035.0, 20040.0),
        make_bar("NAS100", "M5", t0 + 300, 20040.0, 20075.0, 20038.0, 20065.0),  # OB SELL
        make_bar("NAS100", "M5", t0 + 600, 20065.0, 20066.0, 19995.0, 20000.0),  # impulso bajista
    ]
    ob_sell = detect_order_block_for_break(
        bars_sell, bars_sell[2].open_time, "SELL", "NAS100", "M5", "BOS:2", 2.0,
        available_from_utc=bars_sell[2].close_time,
    )
    assert ob_sell is not None
    assert ob_sell.zone_low == 20040.0 and ob_sell.zone_high == 20065.0
    assert ob_sell.wick_high == 20075.0 and ob_sell.wick_low == 20038.0


# ---------------------------------------------------------------------------
# 4 & 5. BOS, CHoCH, MSS, wick-break exclusion y desplazamiento ATR
# ---------------------------------------------------------------------------
def test_smc_bos_choch_mss_and_displacement_rules():
    t0 = int(datetime(2026, 11, 20, 10, 0, tzinfo=UTC).timestamp())
    # 1) Regla de desplazamiento puro
    atr = 2.0
    ok_buy, r_buy = evaluate_displacement(make_bar("XAUUSD", "M5", t0, 3000.0, 3002.6, 2999.9, 3002.1), atr, 1.0, "BUY")
    assert ok_buy and r_buy == pytest.approx(1.05, abs=1e-4)
    bad_small, _ = evaluate_displacement(make_bar("XAUUSD", "M5", t0, 3000.0, 3003.0, 2999.0, 3001.5), atr, 1.0, "BUY")
    assert not bad_small  # 1.5 / 2.0 = 0.75 < 1.0
    bad_dir, _ = evaluate_displacement(make_bar("XAUUSD", "M5", t0, 3005.0, 3005.2, 3000.0, 3000.5), atr, 1.0, "BUY")
    assert not bad_dir  # vela bajista no puede ser desplazamiento alcista

    # 2) Secuencia causal con: pivotes alcistas -> BOS alcista -> retroceso -> CHoCH débil vs MSS fuerte
    # Construimos barras de rango ~2.0 para ATR ~2.0, formando SL@3000, SH@3005, SL(HL)@3002, ruptura SH->BOS, luego quiebre de HL
    seq = [
        (3001.0, 3002.0, 3000.5, 3001.2),  # 0
        (3001.2, 3002.5, 3000.8, 3001.8),  # 1
        (3001.8, 3006.0, 3001.5, 3005.2),  # 2: SH = 3006.0 (confirmado al cierre de 4)
        (3005.2, 3005.5, 3003.0, 3003.5),  # 3
        (3003.5, 3004.0, 3002.5, 3002.8),  # 4 -> confirma SH@3006.0 antes de abrir 5
        (3002.8, 3003.2, 3001.0, 3001.5),  # 5: SL = 3001.0 (confirmado al cierre de 7)
        (3001.5, 3003.5, 3001.2, 3003.0),  # 6
        (3003.0, 3004.5, 3002.2, 3004.0),  # 7 -> confirma SL@3001.0 antes de abrir 8
        (3004.0, 3004.8, 3003.0, 3004.4),  # 8
        (3004.4, 3005.8, 3003.8, 3005.0),  # 9
        (3005.0, 3005.9, 3004.2, 3004.6),  # 10
        (3004.6, 3005.7, 3004.0, 3004.8),  # 11
        (3004.8, 3005.6, 3004.1, 3004.9),  # 12
        (3004.9, 3005.8, 3004.3, 3005.1),  # 13
        (3005.1, 3006.5, 3004.8, 3005.3),  # 14: mecha supera 3006.0 pero CLOSE 3005.3 < 3006.0 (NO es BOS!)
        (3005.3, 3009.0, 3005.0, 3008.2),  # 15: cierre 3008.2 > 3006.0 -> BOS BUY
        # Nuevo SL (HL) en 3004.0
        (3008.2, 3008.6, 3006.5, 3007.0),  # 16
        (3007.0, 3007.2, 3004.0, 3004.8),  # 17: SL = 3004.0 (confirmado cierre 19)
        (3004.8, 3006.2, 3004.5, 3005.8),  # 18
        (3005.8, 3006.5, 3005.0, 3005.5),  # 19 -> confirma SL@3004.0
        # Test A: quiebre de 3004.0 con cuerpo mínimo (cierra 3003.8 desde 3004.2 -> CHoCH sin desplazamiento)
        (3004.2, 3004.5, 3003.6, 3003.8),  # 20 -> CHOCH SELL (is_displacement=False)
    ]
    bars_choch = [make_bar("XAUUSD", "M5", t0 + i * 300, *ohlc) for i, ohlc in enumerate(seq)]
    ctx_choch = analyze_smc_structure(bars_choch, "M5", bars_choch[-1].close_time)
    kinds = [(e.kind, e.direction, e.break_bar_open_utc) for e in ctx_choch.events]
    assert not any(k[2] == bars_choch[14].open_time for k in kinds)  # mecha sin cierre NO rompe estructura
    assert any(e.kind == "BOS" and e.direction == "BUY" and e.break_bar_open_utc == bars_choch[15].open_time for e in ctx_choch.events)
    assert any(e.kind == "CHOCH" and e.direction == "SELL" and not e.is_displacement for e in ctx_choch.events)

    # Test B: misma barra 20 pero con gran cuerpo bajista coherente (>= 1.0 ATR) -> MSS SELL
    bars_mss = list(bars_choch[:-1]) + [make_bar("XAUUSD", "M5", t0 + 20 * 300, 3005.5, 3005.7, 3000.0, 3000.4)]
    ctx_mss = analyze_smc_structure(bars_mss, "M5", bars_mss[-1].close_time)
    assert any(e.kind == "MSS" and e.direction == "SELL" and e.is_displacement for e in ctx_mss.events)


# ---------------------------------------------------------------------------
# 6, 7 & 8. Dealing Range (Premium/Discount/OTE), mitigación, no reutilización e invalidación
# ---------------------------------------------------------------------------
def test_smc_dealing_range_zone_mitigation_and_invalidation():
    dr = DealingRange(
        symbol="XAUUSD", timeframe="H1", as_of_utc=1000, direction_context="BULLISH",
        range_low=3000.0, range_high=3100.0, equilibrium=3050.0,
        ote_buy_low=3021.0, ote_buy_high=3038.0,
        ote_sell_low=3062.0, ote_sell_high=3079.0,
        low_confirmed_utc=900, high_confirmed_utc=950,
    )
    c_disc = dr.classify_price(3030.0, "BUY")
    assert c_disc["zone"] == "DISCOUNT" and c_disc["in_discount"] and c_disc["in_ote"]
    c_prem = dr.classify_price(3070.0, "SELL")
    assert c_prem["zone"] == "PREMIUM" and c_prem["in_premium"] and c_prem["in_ote"]
    c_eq = dr.classify_price(3050.0, "BUY")
    assert c_eq["zone"] == "EQUILIBRIUM" and not c_eq["in_discount"] and not c_eq["in_premium"]

    t0 = 10_000
    fvg = FairValueGap(
        zone_id="FVG:1", symbol="XAUUSD", timeframe="M5", direction="BUY",
        formed_at_utc=t0 - 600, available_from_utc=t0, expires_at_utc=t0 + 86400,
        zone_low=3010.0, zone_high=3020.0, midpoint=3015.0, size=10.0,
        bar1_open_utc=t0 - 900, bar2_open_utc=t0 - 600, bar3_open_utc=t0 - 300,
    )
    # Toque parcial sin llegar al 50% (low=3018.0) -> PARTIALLY_MITIGATED
    update_zone_lifecycle(fvg, [make_bar("XAUUSD", "M5", t0, 3025.0, 3026.0, 3018.0, 3022.0)], t0 + 300, tick_size=0.01)
    assert fvg.status == ZoneStatus.PARTIALLY_MITIGATED
    # Mitigación completa al 50% (low=3014.5) -> MITIGATED y no vuelve a AVAILABLE luego
    update_zone_lifecycle(fvg, [make_bar("XAUUSD", "M5", t0 + 300, 3022.0, 3024.0, 3014.5, 3021.0)], t0 + 600, tick_size=0.01)
    assert fvg.status == ZoneStatus.MITIGATED
    update_zone_lifecycle(fvg, [make_bar("XAUUSD", "M5", t0 + 600, 3021.0, 3030.0, 3020.5, 3029.0)], t0 + 900, tick_size=0.01)
    assert fvg.status == ZoneStatus.MITIGATED

    # Invalidación por cierre debajo del extremo del OB (wick_low=3005.0, close=3004.0)
    ob = OrderBlock(
        zone_id="OB:1", symbol="XAUUSD", timeframe="M5", direction="BUY",
        formed_at_utc=t0 - 300, available_from_utc=t0, expires_at_utc=t0 + 86400,
        zone_low=3008.0, zone_high=3012.0, midpoint=3010.0,
        wick_low=3005.0, wick_high=3013.0, ob_bar_open_utc=t0 - 600,
        displacement_ratio=2.0, associated_break_id="BOS:1",
    )
    update_zone_lifecycle(ob, [make_bar("XAUUSD", "M5", t0, 3009.0, 3010.0, 3003.5, 3004.0)], t0 + 300, tick_size=0.01)
    assert ob.status == ZoneStatus.INVALIDATED


# ---------------------------------------------------------------------------
# 9. Expiraciones: Zonas 24h, ventana M5 reversal/FVG y PDH/PDL máximo 4 días/96h
# ---------------------------------------------------------------------------
def test_smc_expirations_zones_setups_and_pdh_pdl_causality(tmp_path):
    _, cfg = _smc_cfg(tmp_path, enabled_mods=[ModalityId.XAUUSD_SMC_REVERSAL.value])
    t0 = int(datetime(2026, 11, 20, 14, 0, tzinfo=UTC).timestamp())

    # 1) Expiración de zona por TTL
    fvg_exp = FairValueGap(
        zone_id="FVG:EXP", symbol="XAUUSD", timeframe="M5", direction="SELL",
        formed_at_utc=t0 - 600, available_from_utc=t0, expires_at_utc=t0 + 3600,
        zone_low=3010.0, zone_high=3020.0, midpoint=3015.0, size=10.0,
        bar1_open_utc=t0 - 900, bar2_open_utc=t0 - 600, bar3_open_utc=t0 - 300,
    )
    update_zone_lifecycle(fvg_exp, [], t0 + 3600, tick_size=0.01)
    assert fvg_exp.status == ZoneStatus.EXPIRED

    # 2) Expiración de setup Reversal tras superar reversal_sweep_to_mss_bars (6 velas M5 sin MSS)
    h1_bars = _make_trend_h1_bars("XAUUSD", t0 - 36 * 3600, "BUY", count=30)
    warmup = _build_m5_warmup("XAUUSD", t0 - 16 * 300, 16, 3000.0, 0.01)
    clk = VirtualClock(warmup[0].close_time)
    eng = SMCStrategyEngine(cfg, clk)
    for b in warmup:
        clk.set_time(b.close_time)
        eng.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=[x for x in warmup if x.close_time <= b.close_time], m15_bars=[], h1_bars=h1_bars, h4_bars=None, levels=[], tick_size=0.01, now_utc=b.close_time)

    last_t = warmup[-1].open_time
    ext_lvl = LiquidityLevel(
        level_id="PDL:EXP_TEST", symbol="XAUUSD", level_type="PDL",
        direction_side="LOW", price=2999.0, formed_at_utc=t0 - 7200, available_from_utc=t0 - 7200,
        origin_session="DAILY", operational_date="2026-11-19",
        status=LevelStatus.AVAILABLE, category="DAILY", liquidity_scope="EXTERNAL",
        expires_at_utc=t0 + 86400,
    )
    # Vela que barre 2999.0 y cierra por encima (2999.8) sin romper extremo posterior
    sw_bar = make_bar("XAUUSD", "M5", last_t + 300, 3000.2, 3000.5, 2998.0, 2999.8)
    m5_seq = list(warmup) + [sw_bar]
    clk.set_time(sw_bar.close_time)
    sigs, trs, _ = eng.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=m5_seq, m15_bars=[], h1_bars=h1_bars, h4_bars=None, levels=[ext_lvl], tick_size=0.01, now_utc=sw_bar.close_time)
    assert any(t.to_state == SetupState.SWEEP_DETECTED.value for t in trs)
    assert len(sigs) == 0

    # Avanzar 7 velas laterales sin MSS -> debe expirar por CONFIRMATION_TIMEOUT
    exp_trs = []
    for k in range(1, 8):
        bk = make_bar("XAUUSD", "M5", sw_bar.open_time + k * 300, 2999.8, 3000.4, 2999.2, 3000.0)
        m5_seq.append(bk)
        clk.set_time(bk.close_time)
        _, t_step, _ = eng.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=m5_seq, m15_bars=[], h1_bars=h1_bars, h4_bars=None, levels=[ext_lvl], tick_size=0.01, now_utc=bk.close_time)
        exp_trs.extend(t_step)
    assert any(t.to_state == SetupState.SETUP_EXPIRED.value for t in exp_trs)

    # 2b) Invalidación de setup Reversal al romper extremo del barrido antes de completar MSS
    clk_inv = VirtualClock(warmup[0].close_time)
    eng_inv = SMCStrategyEngine(cfg, clk_inv)
    ext_lvl_inv = copy.deepcopy(ext_lvl)
    ext_lvl_inv.status = LevelStatus.AVAILABLE
    ext_lvl_inv.swept_at_utc = None
    for b in warmup:
        clk_inv.set_time(b.close_time)
        eng_inv.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=[x for x in warmup if x.close_time <= b.close_time], m15_bars=[], h1_bars=h1_bars, h4_bars=None, levels=[], tick_size=0.01, now_utc=b.close_time)
    clk_inv.set_time(sw_bar.close_time)
    eng_inv.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=list(warmup) + [sw_bar], m15_bars=[], h1_bars=h1_bars, h4_bars=None, levels=[ext_lvl_inv], tick_size=0.01, now_utc=sw_bar.close_time)
    break_bar = make_bar("XAUUSD", "M5", sw_bar.open_time + 300, 2999.8, 3000.0, 2997.0, 2997.5)
    clk_inv.set_time(break_bar.close_time)
    _, inv_trs, _ = eng_inv.process_closed_bars(symbol="XAUUSD", m1_bars=[], m5_bars=list(warmup) + [sw_bar, break_bar], m15_bars=[], h1_bars=h1_bars, h4_bars=None, levels=[ext_lvl_inv], tick_size=0.01, now_utc=break_bar.close_time)
    assert any(t.to_state == SetupState.SETUP_INVALIDATED.value and t.rejection_code == RejectionCode.SETUP_EXTREME_INVALIDATED.value for t in inv_trs)

    # 3) PDH/PDL causalidad: lookback máximo 4 días, vencimiento 96h y reemplazo por día más nuevo
    d1_start = int(datetime(2026, 11, 10, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    d6_end = int(datetime(2026, 11, 17, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    daily_bars = []
    cur = d1_start
    while cur < d6_end:
        daily_bars.append(make_bar("XAUUSD", "M5", cur, 3000.0, 3020.0, 2990.0, 3005.0))
        cur += 300
    _, lvls = compute_sessions_and_liquidity("XAUUSD", daily_bars, d6_end + 300, 0.01, 20, {})
    pdh_pdl = [lv for lv in lvls if lv.category == "DAILY"]
    # Solo los PDH/PDL del último día válido deben quedar AVAILABLE; los anteriores deben quedar EXPIRED y ninguno > 4 días debe seguir AVAILABLE
    avail_daily = [lv for lv in pdh_pdl if lv.status == LevelStatus.AVAILABLE]
    assert len(avail_daily) == 2
    assert {lv.level_type for lv in avail_daily} == {"PDH", "PDL"}
    assert all((d6_end + 300 - lv.available_from_utc) <= 4 * 86400 for lv in avail_daily)


# ---------------------------------------------------------------------------
# 10. Simetría estricta BUY/SELL para Reversal y Continuation en XAUUSD y NAS100
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("symbol,tick", [("XAUUSD", 0.01), ("NAS100", 0.1)])
@pytest.mark.parametrize("direction", ["BUY", "SELL"])
def test_smc_strict_buy_sell_symmetry_reversal_and_continuation(tmp_path, symbol: str, tick: float, direction: str):
    t0 = int(datetime(2026, 11, 19, 10, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())  # dentro de ventana NAS100 NY
    mod_rev = ModalityId.XAUUSD_SMC_REVERSAL.value if symbol == "XAUUSD" else ModalityId.NAS100_SMC_REVERSAL.value
    mod_cont = ModalityId.XAUUSD_SMC_CONTINUATION.value if symbol == "XAUUSD" else ModalityId.NAS100_SMC_CONTINUATION.value
    _, cfg = _smc_cfg(tmp_path, enabled_mods=[mod_rev, mod_cont])

    base = 3000.0 if symbol == "XAUUSD" else 20000.0
    step = 1.0 if symbol == "XAUUSD" else 10.0
    h1_bars = _make_trend_h1_bars(symbol, t0 - 30 * 3600, direction, count=24)

    # A) Probar SMC CONTINUATION (H1 aligned + M5 BOS c/ desplazamiento + OB + primer FVG)
    # Construimos 16 velas warmup y pivote claro + BOS con vela contraria (OB) + desplazamiento + FVG
    warmup = _build_m5_warmup(symbol, t0 - 20 * 300, 14, base, tick)
    lt = warmup[-1].open_time
    if direction == "BUY":
        # Swings previos: SL=base-2*step, SH=base+2*step confirmado antes de ruptura, vela OB bajista, BOS BUY + FVG
        custom = [
            (base, base + 0.5 * step, base - 2.0 * step, base - 0.5 * step),  # -4 SL
            (base - 0.5 * step, base + 1.0 * step, base - 1.2 * step, base + 0.8 * step),  # -3
            (base + 0.8 * step, base + 2.0 * step, base + 0.2 * step, base + 1.5 * step),  # -2 SH (confirmado en 0)
            (base + 1.5 * step, base + 1.6 * step, base + 0.5 * step, base + 0.8 * step),  # -1
            (base + 0.8 * step, base + 1.2 * step, base + 0.3 * step, base + 0.6 * step),  # 0 (confirma SH@base+2*step)
            (base + 0.6 * step, base + 0.9 * step, base - 0.5 * step, base - 0.1 * step),  # 1 vela bajista = OB BUY
            (base - 0.1 * step, base + 6.5 * step, base - 0.2 * step, base + 6.0 * step),  # 2 BOS BUY c/ desplazamiento fuerte
            (base + 6.0 * step, base + 7.5 * step, base + 3.0 * step, base + 7.0 * step),  # 3 cierra FVG [0.9*step, 3.0*step]
        ]
    else:
        custom = [
            (base, base + 2.0 * step, base - 0.5 * step, base + 0.5 * step),
            (base + 0.5 * step, base + 1.2 * step, base - 1.0 * step, base - 0.8 * step),
            (base - 0.8 * step, base - 0.2 * step, base - 2.0 * step, base - 1.5 * step),  # SH/SL simétrico: SL=base-2*step
            (base - 1.5 * step, base - 0.5 * step, base - 1.6 * step, base - 0.8 * step),
            (base - 0.8 * step, base - 0.3 * step, base - 1.2 * step, base - 0.6 * step),  # confirma SL@base-2*step
            (base - 0.6 * step, base + 0.5 * step, base - 0.9 * step, base + 0.1 * step),  # vela alcista = OB SELL
            (base + 0.1 * step, base + 0.2 * step, base - 6.5 * step, base - 6.0 * step),  # BOS SELL c/ desplazamiento
            (base - 6.0 * step, base - 3.0 * step, base - 7.5 * step, base - 7.0 * step),  # cierra FVG bajista
        ]
    bars_cont = warmup + [make_bar(symbol, "M5", lt + (i + 1) * 300, *ohlc) for i, ohlc in enumerate(custom)]
    clk = VirtualClock(bars_cont[0].close_time)
    eng_cont = SMCStrategyEngine(cfg, clk)
    emitted_cont = []
    for k in range(13, len(bars_cont)):
        bk = bars_cont[k]
        clk.set_time(bk.close_time)
        sigs, _, _ = eng_cont.process_closed_bars(
            symbol=symbol, m1_bars=[], m5_bars=bars_cont[: k + 1], m15_bars=[],
            h1_bars=h1_bars, h4_bars=None, levels=[], tick_size=tick, now_utc=bk.close_time,
        )
        emitted_cont.extend(sigs)
    assert any(s.setup_family == "SMC_CONTINUATION_BOS_OB_FVG" and s.direction.value == direction for s in emitted_cont)

    # B) Probar SMC REVERSAL (Barrido externo + MSS M5 contrario con desplazamiento + primer FVG)
    _, cfg_rev = _smc_cfg(tmp_path, enabled_mods=[mod_rev])
    clk2 = VirtualClock(bars_cont[0].close_time)
    eng_rev = SMCStrategyEngine(cfg_rev, clk2)
    # Nivel externo en sentido contrario al futuro trade (LOW para BUY, HIGH para SELL)
    if direction == "BUY":
        rev_custom = [
            (base, base + 1.0 * step, base - 0.8 * step, base + 0.2 * step),
            (base + 0.2 * step, base + 2.5 * step, base + 0.0, base + 2.0 * step),  # SH en +2.5*step
            (base + 2.0 * step, base + 2.2 * step, base + 0.4 * step, base + 0.8 * step),
            (base + 0.8 * step, base + 1.0 * step, base - 1.5 * step, base - 1.2 * step),  # confirma SH & hace SL (-1.5)
            (base - 1.2 * step, base - 0.5 * step, base - 2.0 * step, base - 1.8 * step),  # tendencia baja para trend_dir=BEARISH
            (base - 1.8 * step, base - 0.8 * step, base - 3.0 * step, base - 2.5 * step),  # SL (LL) y confirma SH menor
            (base - 2.5 * step, base - 0.6 * step, base - 2.6 * step, base - 1.0 * step),  # SH (LH) en -0.6*step (confirmado en 8)
            (base - 1.0 * step, base - 0.8 * step, base - 2.2 * step, base - 2.0 * step),
            (base - 2.0 * step, base - 1.4 * step, base - 4.8 * step, base - 2.6 * step),  # BARRIDO debajo de -3.5*step & recup sobre -3.5*step!
            (base - 2.6 * step, base + 3.2 * step, base - 2.7 * step, base + 2.8 * step),  # MSS BUY c/ desplazamiento (rompe LH -0.6*step)
            (base + 2.8 * step, base + 4.2 * step, base + 1.0 * step, base + 3.8 * step),  # cierra FVG BUY [-1.4*step, +1.0*step]
        ]
        lvl_rev = LiquidityLevel(
            level_id=f"REV:{symbol}:LOW", symbol=symbol, level_type="PDL",
            direction_side="LOW", price=base - 3.5 * step, formed_at_utc=t0 - 10000,
            available_from_utc=t0 - 10000, origin_session="DAILY", operational_date="2026-11-18",
            status=LevelStatus.AVAILABLE, category="DAILY", liquidity_scope="EXTERNAL", expires_at_utc=t0 + 86400,
        )
    else:
        rev_custom = [
            (base, base + 0.8 * step, base - 0.5 * step, base + 0.4 * step),
            (base + 0.4 * step, base + 2.5 * step, base + 0.2 * step, base + 2.0 * step),  # SH en +2.5*step
            (base + 2.0 * step, base + 2.2 * step, base + 0.8 * step, base + 1.0 * step),
            (base + 1.0 * step, base + 1.5 * step, base + 0.4 * step, base + 1.2 * step),  # confirma SH(+2.5)
            (base + 1.2 * step, base + 2.6 * step, base + 1.0 * step, base + 2.6 * step),  # rompe SH(+2.5) -> BOS BUY (trend_dir=BULLISH)
            (base + 2.6 * step, base + 3.0 * step, base + 1.5 * step, base + 2.5 * step),  # SH (HH) en +3.0*step
            (base + 2.5 * step, base + 2.6 * step, base + 0.6 * step, base + 1.0 * step),  # SL (HL) en +0.6*step (confirmado en 8)
            (base + 1.0 * step, base + 2.2 * step, base + 0.8 * step, base + 2.0 * step),
            (base + 2.0 * step, base + 4.8 * step, base + 1.4 * step, base + 2.6 * step),  # BARRIDO sobre +3.5*step & recup
            (base + 2.6 * step, base + 2.7 * step, base - 3.2 * step, base - 2.8 * step),  # MSS SELL c/ desplazamiento (rompe HL +0.6*step)
            (base - 2.8 * step, base - 1.0 * step, base - 4.2 * step, base - 3.8 * step),  # cierra FVG SELL [-1.0*step, +1.4*step]
        ]
        lvl_rev = LiquidityLevel(
            level_id=f"REV:{symbol}:HIGH", symbol=symbol, level_type="PDH",
            direction_side="HIGH", price=base + 3.5 * step, formed_at_utc=t0 - 10000,
            available_from_utc=t0 - 10000, origin_session="DAILY", operational_date="2026-11-18",
            status=LevelStatus.AVAILABLE, category="DAILY", liquidity_scope="EXTERNAL", expires_at_utc=t0 + 86400,
        )
    bars_rev = warmup + [make_bar(symbol, "M5", lt + (i + 1) * 300, *ohlc) for i, ohlc in enumerate(rev_custom)]
    emitted_rev = []
    for k in range(13, len(bars_rev)):
        bk = bars_rev[k]
        clk2.set_time(bk.close_time)
        sigs, _, _ = eng_rev.process_closed_bars(
            symbol=symbol, m1_bars=[], m5_bars=bars_rev[: k + 1], m15_bars=[],
            h1_bars=h1_bars, h4_bars=None, levels=[lvl_rev], tick_size=tick, now_utc=bk.close_time,
        )
        emitted_rev.extend(sigs)
    assert any(s.setup_family == "SMC_REVERSAL_ICT2022" and s.direction.value == direction for s in emitted_rev)


# ---------------------------------------------------------------------------
# 11, 12, 13 & 14. Broker Virtual Limit Orders:
#   - Ejecución pasiva en retroceso válido
#   - Expiración si no hay retroceso (sin ejecución fantasma)
#   - Rechazo 10015 cuando el precio ya cruzó antes de emitir
#   - Gap a través de orden limit (relleno conservador al open) y gap a través de SL
# ---------------------------------------------------------------------------
def test_virtual_broker_limit_orders_fill_expire_reject10015_and_gaps():
    spec = default_xau_spec()
    t0 = int(datetime(2026, 11, 20, 14, 0, tzinfo=UTC).timestamp())
    clk = VirtualClock(t0)

    bars_m1 = [
        make_bar("XAUUSD", "M1", t0, 3010.0, 3011.0, 3009.0, 3010.0),         # emisión limit @ 3005.0 (quote 3010/3010.2)
        make_bar("XAUUSD", "M1", t0 + 60, 3010.0, 3012.0, 3007.0, 3008.0),    # no toca 3005.0
        make_bar("XAUUSD", "M1", t0 + 120, 3008.0, 3008.5, 3004.5, 3005.5),   # toca 3005.0 -> FILL BUY_LIMIT!
        make_bar("XAUUSD", "M1", t0 + 180, 3005.5, 3022.0, 3005.2, 3020.0),   # alcanza TP 3020.0 -> CLOSE TP!
    ]
    vb = VirtualBrokerGateway(clk, {"XAUUSD": spec}, {("XAUUSD", "M1"): bars_m1}, {}, vb_cfg=VirtualBrokerConfig(initial_balance_usd=10000.0))
    assert vb.initialize()

    # 1) Precio limit ya cruzado (BUY_LIMIT >= ask=3010.2) debe rechazarse con retcode=10015
    bad_res = vb.order_send({"action": 5, "symbol": "XAUUSD", "volume": 0.1, "type": 2, "price": 3011.0, "sl": 3000.0, "tp": 3025.0, "magic": 26130101, "type_time": 1, "expiration": t0 + 600})
    assert bad_res.retcode == 10015

    # 2) Orden BUY_LIMIT válida @ 3005.0 (SL 3000.0, TP 3020.0)
    ok_res = vb.order_send({"action": 5, "symbol": "XAUUSD", "volume": 0.1, "type": 2, "price": 3005.0, "sl": 3000.0, "tp": 3020.0, "magic": 26130101, "type_time": 1, "expiration": t0 + 600})
    assert ok_res.retcode in (10008, 10009)
    assert len(vb.orders_get()) == 1 and len(vb.positions_get()) == 0

    clk.set_time(t0 + 120)
    vb.advance_to(t0 + 120)
    assert len(vb.orders_get()) == 1 and len(vb.positions_get()) == 0

    clk.set_time(t0 + 180)
    vb.advance_to(t0 + 180)
    assert len(vb.orders_get()) == 0 and len(vb.positions_get()) == 1
    assert vb.positions_get()[0].price_open == pytest.approx(3005.0)

    clk.set_time(t0 + 240)
    vb.advance_to(t0 + 240)
    assert len(vb.positions_get()) == 0
    close_deals = [d for d in vb.deals if d.entry == 1]
    assert close_deals and close_deals[-1].reason == 5 and close_deals[-1].profit > 0

    # 3) Orden limit que expira sin llenarse
    t1 = t0 + 1000
    bars_exp = [
        make_bar("XAUUSD", "M1", t1, 3010.0, 3012.0, 3009.0, 3011.0),
        make_bar("XAUUSD", "M1", t1 + 60, 3011.0, 3020.0, 3010.5, 3018.0),
    ]
    clk2 = VirtualClock(t1)
    vb2 = VirtualBrokerGateway(clk2, {"XAUUSD": spec}, {("XAUUSD", "M1"): bars_exp}, {})
    vb2.initialize()
    res_e = vb2.order_send({"action": 5, "symbol": "XAUUSD", "volume": 0.1, "type": 2, "price": 3004.0, "sl": 2999.0, "tp": 3020.0, "magic": 26130101, "type_time": 1, "expiration": t1 + 90})
    assert res_e.retcode in (10008, 10009)
    lo_ref = vb2.orders_get()[0]
    clk2.set_time(t1 + 120)
    vb2.advance_to(t1 + 120)
    assert len(vb2.orders_get()) == 0 and len(vb2.positions_get()) == 0
    assert lo_ref.state == "EXPIRED"

    # 4) Gap a través de BUY_LIMIT (abre debajo del limit -> llena al open conservador) + gap debajo de SL
    t2 = t0 + 2000
    bars_gap = [
        make_bar("XAUUSD", "M1", t2, 3010.0, 3010.5, 3009.5, 3010.0),
        make_bar("XAUUSD", "M1", t2 + 60, 3003.0, 3004.0, 3002.5, 3003.5),  # abre en 3003 < limit 3005 (pero > SL 3000)
        make_bar("XAUUSD", "M1", t2 + 120, 2997.0, 2997.5, 2996.0, 2996.5), # gap por debajo de SL 3000 -> cierra @ 2997!
    ]
    clk3 = VirtualClock(t2)
    vb3 = VirtualBrokerGateway(clk3, {"XAUUSD": spec}, {("XAUUSD", "M1"): bars_gap}, {})
    vb3.initialize()
    vb3.order_send({"action": 5, "symbol": "XAUUSD", "volume": 0.1, "type": 2, "price": 3005.0, "sl": 3000.0, "tp": 3020.0, "magic": 26130101, "type_time": 1, "expiration": t2 + 600})
    clk3.set_time(t2 + 120)
    vb3.advance_to(t2 + 120)
    pos_g = vb3.positions_get()[0]
    assert pos_g.price_open <= 3003.11  # llenó al gap favorable/real de mercado (< 3005)
    clk3.set_time(t2 + 180)
    vb3.advance_to(t2 + 180)
    assert len(vb3.positions_get()) == 0
    close_g = [d for d in vb3.deals if d.entry == 1][-1]
    assert close_g.reason == 4  # SL
    assert close_g.price <= 2997.1  # cerró al precio gapped, no al 3000 ideal


# ---------------------------------------------------------------------------
# 15, 16 & 17. Reserva de riesgo con órdenes pendientes, cancelación, TP estructural >=2R (2.5R, 4R, >4R) vs RR_BELOW_2
# ---------------------------------------------------------------------------
def test_smc_risk_pending_reservation_structural_tp_and_rr_below_2(temp_env):
    _, cfg_path, cfg_base, _ = temp_env
    _, cfg = _smc_cfg(cfg_path.parent)
    db = Database(cfg_path.parent / "risk_smc.sqlite3")
    spec = default_xau_spec()
    t0 = int(datetime(2026, 11, 20, 14, 0, tzinfo=UTC).timestamp())
    clk = VirtualClock(t0)

    bars_m1 = [make_bar("XAUUSD", "M1", t0, 3006.0, 3006.5, 3005.5, 3006.0)]
    vb = VirtualBrokerGateway(clk, {"XAUUSD": spec}, {("XAUUSD", "M1"): bars_m1}, {})
    vb.initialize()
    quote = QuoteTick("XAUUSD", t0, t0 * 1000, 3006.0, 3006.2, 0.01)

    # A) TP Estructural a ~2.5R neto, ~4.0R y ~6.5R SIN recorte artificial a 4R
    for rr_mult in (2.5, 4.0, 6.5):
        sl_px = 3000.0
        entry_px = 3004.0
        lvl_t = LiquidityLevel(
            level_id=f"TGT:{rr_mult}", symbol="XAUUSD", level_type="H1_SWING_HIGH",
            direction_side="HIGH", price=entry_px + 4.5 * (rr_mult + 0.4),
            formed_at_utc=t0 - 3600, available_from_utc=t0 - 3600,
            origin_session="H1", operational_date="2026-11-20",
            status=LevelStatus.AVAILABLE, category="H1_STRUCTURE", liquidity_scope="EXTERNAL",
        )
        plan = evaluate_smc_trade_plan(
            vb, cfg, spec, quote, Side.BUY, entry_px, sl_px, [lvl_t],
            free_margin_usd=10000.0, risk_budget_for_trade_usd=25.0, now_utc=t0,
        )
        assert plan.approved, plan.reason
        assert plan.tp_method == "STRUCTURAL_SMC"
        assert plan.expected_rr >= 2.0
        if rr_mult > 4.0:
            assert plan.expected_rr > 5.0  # NO recortado artificialmente a 4.0R!

    # B) Objetivo estructural < 2.0R neto -> RR_BELOW_2
    low_tgt = LiquidityLevel(
        level_id="TGT:LOW", symbol="XAUUSD", level_type="PDH",
        direction_side="HIGH", price=3008.0,  # desde 3004 con SL 3000 -> ~1R bruto < 2R
        formed_at_utc=t0 - 3600, available_from_utc=t0 - 3600,
        origin_session="DAILY", operational_date="2026-11-20",
        status=LevelStatus.AVAILABLE, category="DAILY", liquidity_scope="EXTERNAL",
    )
    rej_plan = evaluate_smc_trade_plan(
        vb, cfg, spec, quote, Side.BUY, 3004.0, 3000.0, [low_tgt],
        free_margin_usd=10000.0, risk_budget_for_trade_usd=25.0, now_utc=t0,
    )
    assert not rej_plan.approved and rej_plan.rejection_code == RejectionCode.RR_BELOW_2.value

    # C) V1.2 evaluate_trade_plan sigue exigiendo >= 4R fijo intacto
    v12_plan = evaluate_trade_plan(
        vb, cfg_base, spec, QuoteTick("XAUUSD", t0, t0 * 1000, 3004.0, 3004.2, 0.01),
        Side.BUY, 3000.0, [LiquidityLevel(level_id="V12:1", symbol="XAUUSD", level_type="PDH", direction_side="HIGH", price=3012.0, formed_at_utc=t0 - 3600, available_from_utc=t0 - 3600, origin_session="DAILY", operational_date="2026-11-20", status=LevelStatus.AVAILABLE, category="DAILY")],
        free_margin_usd=10000.0, risk_budget_for_trade_usd=25.0, now_utc=t0,
    )
    assert not v12_plan.approved  # < 4R neto en V1.2

    # D) Contabilización atómica de reservas con órdenes pendientes (<=3 / <=$75) y liberación al cancelar
    rbm = RiskBudgetManager(db, cfg, clk)
    ok1, r1, _ = rbm.try_reserve_atomic(ModalityId.XAUUSD_SMC_REVERSAL.value, "S1", "XAUUSD", 25.0, 10000.0, t0)
    ok2, r2, _ = rbm.try_reserve_atomic(ModalityId.XAUUSD_SMC_CONTINUATION.value, "S2", "XAUUSD", 25.0, 10000.0, t0)
    ok3, r3, _ = rbm.try_reserve_atomic(ModalityId.NAS100_SMC_REVERSAL.value, "S3", "NAS100", 25.0, 10000.0, t0)
    assert ok1 and ok2 and ok3
    # Un 4to intento simultáneo debe bloquearse mientras las 3 pendientes/abiertas reservan $75
    ok4, r4, msg4 = rbm.try_reserve_atomic(ModalityId.NAS100_SMC_CONTINUATION.value, "S4", "NAS100", 25.0, 10000.0, t0)
    assert not ok4 and r4 is None
    # Al liberar una reserva (por cancelación/expiración limit), vuelve a haber cupo
    rbm.release_reservation(r3, "CANCELLED")
    ok4_after, r4_after, _ = rbm.try_reserve_atomic(ModalityId.NAS100_SMC_CONTINUATION.value, "S4", "NAS100", 25.0, 10000.0, t0)
    assert ok4_after and r4_after is not None

    # E) Cancelación real de orden pending LIMIT en ExecutionManager por objetivo consumido / noticia y liberación de cupo
    from nanoliquidity.execution import ExecutionManager
    db_c = Database(cfg_path.parent / "risk_cancel.sqlite3")
    rbm_c = RiskBudgetManager(db_c, cfg, clk)
    exec_mgr = ExecutionManager(vb, db_c, cfg, rbm_c, clk)
    ok_pl, msg_pl, _ = exec_mgr.place_pending_limit_order(
        modality=ModalityId.XAUUSD_SMC_REVERSAL.value,
        setup_id="SETUP_CANC_1",
        plan=plan,
        spec=spec,
        expiry_utc=t0 + 3600,
        session_name="NUEVA_YORK_AM",
        entry_reason="Test limit cancel",
        context_snapshot={"signal_time_msc": t0 * 1000},
        equity_usd=10000.0,
        now_utc=t0,
    )
    assert ok_pl, msg_pl
    active_lim = db_c.query_all("SELECT order_ticket, state FROM orders WHERE setup_id='SETUP_CANC_1'")
    assert active_lim and active_lim[0]["state"] == "PLACED"
    assert exec_mgr.cancel_pending_limit_order(int(active_lim[0]["order_ticket"]), "Objetivo consumido antes del retroceso", t0 + 60)
    assert db_c.query_one("SELECT state FROM orders WHERE order_ticket=?", (active_lim[0]["order_ticket"],))["state"] == "CANCELLED"
    assert len(vb.orders_get()) == 0


# ---------------------------------------------------------------------------
# 18. Cero lookahead en H4/H1/M15/M5, FVG, OB y Dealing Range
# ---------------------------------------------------------------------------
def test_smc_zero_lookahead_when_future_bars_change():
    t0 = int(datetime(2026, 11, 18, 0, 0, tzinfo=UTC).timestamp())
    h1_bars = _make_trend_h1_bars("XAUUSD", t0, "BUY", count=32)
    m5_bars = _build_m5_warmup("XAUUSD", t0, 30, 3000.0, 0.01)
    cutoff = h1_bars[19].close_time  # exactamente 20 H1 cerradas = 5 H4 cerradas

    # Escenario A vs Escenario B con barras futuras radicalmente adulteradas después de `cutoff`
    h1_b = list(h1_bars[:20]) + [
        make_bar("XAUUSD", "H1", b.open_time, 9999.0, 12000.0, 100.0, 500.0) for b in h1_bars[20:]
    ]
    m5_future_a = [b for b in m5_bars if b.close_time <= cutoff]
    m5_future_b = m5_future_a + [make_bar("XAUUSD", "M5", cutoff + 300, 9999.0, 10500.0, 1000.0, 2000.0)]

    assert build_causal_h4_bars(h1_bars, cutoff) == build_causal_h4_bars(h1_b, cutoff)
    ctx_a = analyze_smc_structure(h1_bars, "H1", cutoff)
    ctx_b = analyze_smc_structure(h1_b, "H1", cutoff)
    assert ctx_a.bias == ctx_b.bias and len(ctx_a.events) == len(ctx_b.events)
    assert compute_dealing_range(ctx_a, cutoff) == compute_dealing_range(ctx_b, cutoff)
    assert detect_fvgs_in_bars(m5_future_a, "XAUUSD", "M5", cutoff) == detect_fvgs_in_bars(m5_future_b, "XAUUSD", "M5", cutoff)


# ---------------------------------------------------------------------------
# 19. Restricciones horarias NAS100 (09:30-16:00 NY, feriados, early close) sin cerrar posiciones abiertas
# ---------------------------------------------------------------------------
def test_smc_nas100_trading_window_holidays_early_close_and_open_position_untouched(tmp_path):
    cfg_path, cfg = _smc_cfg(tmp_path, enabled_mods=[ModalityId.NAS100_SMC_CONTINUATION.value])
    # Día normal 2026-11-20: 09:29 NY bloqueado, 09:30 NY ok, 15:59 NY ok, 16:00 NY bloqueado
    t_0929 = int(datetime(2026, 11, 20, 9, 29, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    t_0930 = int(datetime(2026, 11, 20, 9, 30, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    t_1559 = int(datetime(2026, 11, 20, 15, 59, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    t_1600 = int(datetime(2026, 11, 20, 16, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    assert not check_smc_trading_window("NAS100", t_0929, cfg)[0]
    assert check_smc_trading_window("NAS100", t_0930, cfg)[0]
    assert check_smc_trading_window("NAS100", t_1559, cfg)[0]
    assert not check_smc_trading_window("NAS100", t_1600, cfg)[0]

    # Feriado observado USA (2026-07-03) y early close Black Friday (2026-11-27 cierre 13:15 NY)
    t_hol = int(datetime(2026, 7, 3, 11, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    t_ec_ok = int(datetime(2026, 11, 27, 13, 10, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    t_ec_blk = int(datetime(2026, 11, 27, 13, 16, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    assert not check_smc_trading_window("NAS100", t_hol, cfg)[0]
    assert check_smc_trading_window("NAS100", t_ec_ok, cfg)[0]
    assert not check_smc_trading_window("NAS100", t_ec_blk, cfg)[0]

    # XAUUSD sigue habilitado 24/5 incluso a las 16:30 NY
    t_1630 = int(datetime(2026, 11, 20, 16, 30, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    assert check_smc_trading_window("XAUUSD", t_1630, cfg)[0]

    # Motor completo con posición NAS100 ya abierta fuera de 16:00 NY: no cierra posición al cruzar 16:00 NY
    spec_nas = default_nas_spec()
    clk = VirtualClock(t_1559)
    bars_map = {
        ("NAS100", "M1"): [make_bar("NAS100", "M1", t_1559, 20000.0, 20010.0, 19990.0, 20005.0), make_bar("NAS100", "M1", t_1600, 20005.0, 20015.0, 19995.0, 20010.0)],
        ("NAS100", "M5"): _build_m5_warmup("NAS100", t_1559 - 20 * 300, 22, 20000.0, 0.1),
        ("NAS100", "M15"): [make_bar("NAS100", "M15", t_1559 - i * 900, 20000.0, 20020.0, 19980.0, 20005.0) for i in range(10, 0, -1)],
        ("NAS100", "H1"): _make_trend_h1_bars("NAS100", t_1559 - 24 * 3600, "BUY", 24),
        ("XAUUSD", "M1"): [make_bar("XAUUSD", "M1", t_1559, 3000.0, 3002.0, 2999.0, 3001.0), make_bar("XAUUSD", "M1", t_1600, 3001.0, 3002.0, 2999.0, 3001.0)],
        ("XAUUSD", "M5"): _build_m5_warmup("XAUUSD", t_1559 - 20 * 300, 22, 3000.0, 0.01),
        ("XAUUSD", "M15"): [make_bar("XAUUSD", "M15", t_1559 - i * 900, 3000.0, 3002.0, 2998.0, 3001.0) for i in range(10, 0, -1)],
        ("XAUUSD", "H1"): _make_trend_h1_bars("XAUUSD", t_1559 - 24 * 3600, "BUY", 24),
    }
    vb = VirtualBrokerGateway(clk, {"NAS100": spec_nas, "XAUUSD": default_xau_spec()}, bars_map, {})
    vb.initialize()
    res_open = vb.order_send({"action": 1, "symbol": "NAS100", "volume": 0.5, "type": 0, "price": 20005.0, "sl": 19950.0, "tp": 20150.0, "magic": 26130104, "type_time": 0, "type_filling": 2})
    assert res_open.retcode == 10009

    cfg["operational_mode"] = "DEMO_ORDERS"
    save_config_atomic(cfg_path, cfg)
    eng = NanoLiquidityEngine(cfg_path, gw=vb, demo_orders_authorized=True, clock=clk, cfg_override=cfg)
    eng.startup(now_utc=t_1559)
    clk.set_time(t_1600 + 60)
    vb.advance_to(t_1600 + 60)
    eng.run_once(now_utc=t_1600 + 60)
    assert len(vb.positions_get()) == 1  # Posición abierta en NAS100 NO se cierra a las 16:00 NY
    eng.shutdown()


# ---------------------------------------------------------------------------
# 20. Flujo completo Backtest único + Paridad determinista + Embudo SMC + Exportaciones + API /api/orders
# ---------------------------------------------------------------------------
def test_smc_backtest_parity_funnel_exports_and_orders_api(tmp_path):
    cfg_path, cfg = _smc_cfg(tmp_path, enabled_mods=[ModalityId.XAUUSD_SMC_CONTINUATION.value])
    wh_dir = tmp_path / "wh"
    wh = HistoryWarehouse(wh_dir)

    # Ventana de 2 días completos con tendencia alcista H1, nivel externo objetivo lejano y patrón BOS+OB+FVG seguido de retroceso al FVG midpoint
    day_prev_start = int(datetime(2026, 11, 18, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    day_act_start = int(datetime(2026, 11, 19, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    end_u = day_act_start + 12 * 3600

    # H1 alcista previo y continuo con swing highs lejanos (> 3025) para RR estructural > 4R
    h1_xau = [
        Bar(b.symbol, b.timeframe, b.open_time, b.close_time, b.open + 25.0, b.high + 25.0, b.low + 25.0, b.close + 25.0, b.tick_volume)
        for b in _make_trend_h1_bars("XAUUSD", day_prev_start - 30 * 3600, "BUY", count=60)
    ]
    # Asegurar día previo con máximo en 3055.0 (en sesión NY, no Asia) para que PDH sea target estructural lejano
    m5_xau: list[Bar] = []
    t = day_prev_start
    while t < day_act_start:
        hi = 3055.0 if t == day_prev_start + 18 * 3600 else 3001.5
        lo = 2990.0 if t == day_prev_start + 19 * 3600 else 2999.0
        m5_xau.append(make_bar("XAUUSD", "M5", t, 3000.0, hi, lo, 3000.5))
        t += 300

    # En el día activo colocamos warmup + BOS BUY c/ OB + FVG [3000.9, 3003.0] + retroceso al 50% (3001.95) y subida a 3055.0!
    warmup_act = _build_m5_warmup("XAUUSD", day_act_start, 14, 3000.0, 0.01)
    lt = warmup_act[-1].open_time
    event_seq = [
        (3000.0, 3000.5, 2998.0, 2999.5),  # SL@2998.0
        (2999.5, 3001.0, 2998.8, 3000.8),
        (3000.8, 3002.0, 3000.2, 3001.5),  # SH@3002.0
        (3001.5, 3001.6, 3000.5, 3000.8),
        (3000.8, 3001.2, 3000.3, 3000.6),  # confirma SH@3002.0
        (3000.6, 3000.9, 2999.5, 2999.9),  # OB BUY
        (2999.9, 3006.5, 2999.8, 3006.0),  # BOS BUY + desplazamiento
        (3006.0, 3007.5, 3003.0, 3007.0),  # cierra FVG BUY [3000.9, 3003.0] -> midpoint ~3001.95
        (3007.0, 3007.2, 3001.5, 3006.0),  # retroceso ejecuta BUY LIMIT @ 3001.95!
        (3006.0, 3056.0, 3005.5, 3055.5),  # alcanza objetivo PDH (3055) > 10R!
    ]
    for i, ohlc in enumerate(event_seq):
        warmup_act.append(make_bar("XAUUSD", "M5", lt + (i + 1) * 300, *ohlc))
    # Completar barras finales hasta end_u
    cur_t = warmup_act[-1].open_time + 300
    while cur_t < end_u:
        warmup_act.append(make_bar("XAUUSD", "M5", cur_t, 3055.0, 3056.0, 3054.0, 3055.2))
        cur_t += 300
    m5_all_xau = m5_xau + warmup_act
    m1_all_xau = [make_bar("XAUUSD", "M1", b.open_time + j * 60, b.open, b.high, b.low, b.close) for b in m5_all_xau for j in range(5)]
    m15_all_xau = _make_trend_h1_bars("XAUUSD", day_prev_start - 30 * 3600, "BUY", 80)
    m15_all_xau = [make_bar("XAUUSD", "M15", day_prev_start - 10 * 900 + k * 900, 3000.0, 3002.0, 2998.0, 3001.0) for k in range(180)]

    _write_bars_to_warehouse(wh, "XAUUSD", "M1", m1_all_xau)
    _write_bars_to_warehouse(wh, "XAUUSD", "M5", m5_all_xau)
    _write_bars_to_warehouse(wh, "XAUUSD", "M15", m15_all_xau)
    _write_bars_to_warehouse(wh, "XAUUSD", "H1", h1_xau)
    _write_bars_to_warehouse(wh, "NAS100", "M1", [make_bar("NAS100", "M1", b.open_time, 20000.0, 20005.0, 19995.0, 20001.0) for b in m1_all_xau[:50]])

    store = BacktestStore(tmp_path / "bt_v13.sqlite3")
    runner = BacktestRunner(cfg_path, wh, store)
    bt_cfg = BacktestRunConfig(
        start_utc=day_act_start,
        end_utc=end_u,
        warmup_days=2,
        modalities=[ModalityId.XAUUSD_SMC_CONTINUATION.value],
        initial_capital_usd=10000.0,
        risk_per_trade_usd=25.0,
        daily_budget_usd=100.0,
        daily_target_usd=100.0,
        min_rr=2.0,
        use_ticks_if_available=False,
        apply_news_filter=False,
        note="V1.3 SMC parity & backtest test",
    )

    r1 = runner.run(bt_cfg, run_id="bt_v13_run_1")
    r2 = runner.run(bt_cfg, run_id="bt_v13_run_2")
    assert r1["status"] == "COMPLETED" and r2["status"] == "COMPLETED"
    rep1 = load_backtest_report(store, "bt_v13_run_1")
    rep2 = load_backtest_report(store, "bt_v13_run_2")

    # 1) Paridad determinista exacta entre corridas independientes sobre mismo núcleo
    assert len(rep1["trades"]) >= 1, f"Funnel={rep1['funnel'].get('smc_funnel')} Rej={rep1['funnel'].get('rejection_breakdown')} Sum={rep1['summary']}"
    assert len(rep1["trades"]) == len(rep2["trades"])
    assert rep1["summary"]["net_usd"] == rep2["summary"]["net_usd"]
    assert rep1["summary"]["tp_method"] == "STRUCTURAL_SMC"

    # 2) Embudo SMC + CSV orders / smc_zones + ZIP visual Audit
    fn_ord, _, raw_ord = export_backtest_data(store, "bt_v13_run_1", "orders")
    fn_zn, _, raw_zn = export_backtest_data(store, "bt_v13_run_1", "smc_zones")
    assert fn_ord.endswith("_orders.csv") and b"LIMIT" in raw_ord
    assert fn_zn.endswith("_smc_zones.csv") and b"FVG" in raw_zn
    assert (rep1["funnel"].get("smc_funnel") or {}).get("bos_events", 0) >= 1
    assert (rep1["funnel"].get("smc_funnel") or {}).get("fvgs_valid", 0) >= 1

    _, zip_bytes = build_visual_audit_zip(wh, store, "bt_v13_run_1")
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = zf.namelist()
        assert "ordenes_limit.csv" in names
        assert "zonas_smc.json" in names
        assert "operaciones.csv" in names
        assert any(n.endswith(".png") for n in names)

    # 3) Verificar endpoint /api/orders en Dashboard API
    app_db = Database(cfg["db_path"])
    with app_db.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO orders(
                order_ticket, attempt_id, modality, magic, symbol, direction, volume,
                requested_price, sl_price, tp_price, state, created_utc, updated_utc,
                order_kind, setup_id, expiry_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                777, "ORD-1", ModalityId.XAUUSD_SMC_CONTINUATION.value, 26130102, "XAUUSD", "BUY",
                0.1, 3001.95, 2997.9, 3054.9, "PLACED", "2026-11-20T00:00:00+00:00",
                "2026-11-20T00:00:00+00:00", "LIMIT", "S1", end_u,
            ),
        )
    app = create_app(cfg_path)
    client = TestClient(app)
    client.post("/api/auth/setup", json={"username": "auditor", "password": "StrongPassword123!"})
    res_ord = client.get("/api/orders")
    assert res_ord.status_code == 200
    assert any(o["order_ticket"] == 777 and o["order_kind"] == "LIMIT" for o in res_ord.json()["orders"])
