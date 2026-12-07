"""Regression checks for SMC liquidity and disabled legacy scanners."""

from datetime import datetime
from pathlib import Path
import ast

import pytest

from nanoliquidity.accounting import AccountingService
from nanoliquidity.liquidity import advance_smc_liquidity_after_bar, evaluate_causal_sweep
from nanoliquidity.models import Bar, LevelStatus, LiquidityLevel, ModalityId
from nanoliquidity.strategy_smc import SMCStrategyEngine
from nanoliquidity.time_utils import TZ_NY


def level(symbol, side, price=100.0, available=0, expires=None):
    return LiquidityLevel(
        level_id=f"{symbol}:{side}:{price}",
        symbol=symbol, level_type="PDH" if side == "HIGH" else "PDL",
        direction_side=side, price=price, formed_at_utc=available,
        available_from_utc=available, origin_session="DAY",
        operational_date="2026-12-01", category="DAILY",
        expires_at_utc=expires,
    )


def bar(symbol, t, o, h, l, c):
    return Bar(symbol, "M5", t, t + 300, o, h, l, c)


@pytest.mark.parametrize("symbol", ["XAUUSD", "NAS100"])
@pytest.mark.parametrize("side", ["HIGH", "LOW"])
def test_touch_then_sweep_is_not_preemptively_consumed(symbol, side):
    lv = level(symbol, side)
    if side == "HIGH":
        touch = bar(symbol, 300, 99, 100, 98, 99)
        sweep = bar(symbol, 600, 99, 101, 98, 99)
        breakthrough = bar(symbol, 900, 99, 102, 98, 101)
    else:
        touch = bar(symbol, 300, 101, 102, 100, 101)
        sweep = bar(symbol, 600, 101, 102, 99, 101)
        breakthrough = bar(symbol, 900, 101, 102, 98, 99)
    advance_smc_liquidity_after_bar([lv], touch, 0.1)
    assert lv.status == LevelStatus.TOUCHED
    assert evaluate_causal_sweep(lv, sweep, touch, 0.1).is_cross
    advance_smc_liquidity_after_bar([lv], sweep, 0.1)
    assert lv.status == LevelStatus.SWEPT
    assert lv.swept_at_utc == sweep.close_time
    advance_smc_liquidity_after_bar([lv], breakthrough, 0.1)
    assert lv.status == LevelStatus.CONSUMED
    assert lv.consumed_at_utc == breakthrough.close_time
    advance_smc_liquidity_after_bar([lv], touch, 0.1)
    assert lv.status == LevelStatus.CONSUMED


def test_liquidity_availability_expiry_and_symbol():
    b = bar("NAS100", 300, 99, 103, 98, 102)
    future = level("NAS100", "HIGH", available=301)
    expired = level("NAS100", "HIGH", expires=600)
    other = level("XAUUSD", "HIGH")
    advance_smc_liquidity_after_bar([future, expired, other], b, 0.1)
    assert future.status == LevelStatus.AVAILABLE
    assert expired.status == LevelStatus.EXPIRED
    assert expired.expired_at_utc == 600
    assert other.status == LevelStatus.AVAILABLE


def test_nas_smc_reversal_sees_sweep_without_orb():
    t = int(datetime(2026, 12, 1, 10, 0, tzinfo=TZ_NY).timestamp())
    cfg = {"modalities": {
        ModalityId.NASDAQ_OPENING_RANGE.value: {"enabled": False},
        ModalityId.NAS100_SMC_REVERSAL.value: {"enabled": True},
        ModalityId.NAS100_SMC_CONTINUATION.value: {"enabled": False},
    }}
    smc = SMCStrategyEngine(cfg)
    lv = level("NAS100", "HIGH", 100, available=t)
    bars = [bar("NAS100", t + i * 300, 98, 99, 97, 98) for i in range(6)]
    bars += [bar("NAS100", t + 6 * 300, 98, 100, 97, 99),
             bar("NAS100", t + 7 * 300, 99, 101, 97, 99)]
    _, transitions, _ = smc.process_closed_bars(
        symbol="NAS100", m1_bars=[], m5_bars=bars, m15_bars=[],
        h1_bars=[], h4_bars=[], levels=[lv], tick_size=0.1,
        now_utc=bars[-1].close_time,
    )
    assert any(tr.to_state == "SWEEP_DETECTED" for tr in transitions)
    assert lv.status == LevelStatus.SWEPT


def test_disabled_and_missed_limit_are_not_execution_errors():
    assert AccountingService.infer_rejection_code("Modalidad deshabilitada") == "MODALITY_DISABLED"
    assert AccountingService.infer_rejection_code("Modalidad SMC deshabilitada") == "MODALITY_DISABLED"
    assert AccountingService.infer_rejection_code("Precio limit (100) ya cruzado respecto a cotización actual") == "LIMIT_PRICE_ALREADY_CROSSED"
    assert AccountingService.infer_rejection_code("Fallo desconocido") == "EXECUTION_ERROR"


def test_orb_scanner_guard_is_present_in_engine():
    # Structural guard test, not a replacement for the full backtest integration.
    src = Path(__file__).resolve().parents[1] / "nanoliquidity" / "engine.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.If)
        and 'self.cfg["modalities"][orb_mod]["enabled"]' in ast.unparse(node.test).replace("'", '"')
        and any(isinstance(ch, ast.Call)
                and ast.unparse(ch.func) == "self.orb_engine.process_closed_bars"
                for statement in node.body for ch in ast.walk(statement))
    ]
    assert len(calls) == 1
