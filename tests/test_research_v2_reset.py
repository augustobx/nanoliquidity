from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from research.v2_reset import COLS, audit_bars, compare_m5, scan_sessions, summarize, run


def make_session(day):
    start = int(datetime.fromisoformat(day + "T09:30:00").replace(tzinfo=ZoneInfo("America/New_York")).timestamp())
    rows = []
    for i in range(390):
        p = 3000.0 + i / 100
        rows.append([start + i*60, start + (i+1)*60, p, p+0.03, p-0.01, p+0.01])
    return pd.DataFrame(rows, columns=COLS)


def test_raw_validation_does_not_silently_keep_duplicate_or_invalid():
    x = make_session("2025-01-06")
    x.loc[10, "high"] = 0
    x = pd.concat([x, x.iloc[[20]]], ignore_index=True)
    cleaned, audit = audit_bars(x, 60)
    assert audit["invalid_rows"] == 1
    assert audit["duplicate_timestamp_rows"] == 2
    assert len(cleaned) == 388
    assert audit["observed_time_gaps"] == 2


@pytest.mark.parametrize("day", ["2025-01-06", "2025-07-07"])
def test_fixed_ny_windows_across_dst(day):
    x, _ = audit_bars(make_session(day), 60)
    rows, rejected = scan_sessions(x)
    assert not rejected
    assert len(rows) == 1
    assert rows.iloc[0].day == day
    assert rows.iloc[0].direction == 1
    assert rows.iloc[0].predictor_bps == pytest.approx(0.30 / 3001.20 * 10000)
    assert rows.iloc[0].signed_gross_bps == pytest.approx(0.30 / 3003.60 * 10000)
    assert summarize(rows)["mean_increment_vs_always_long_bps"] == 0


def test_missing_minute_rejects_session_and_reports_empty_sample():
    x = make_session("2025-07-07").drop(index=30)
    rows, rejected = scan_sessions(x)
    assert rows.empty
    assert rejected[0]["valid_minutes"] == 389
    assert summarize(rows)["gross_mean_bps"] is None


def test_m1_m5_comparison_detects_inconsistent_ohlc():
    x = make_session("2025-01-06")
    m5 = x.iloc[:5]
    y = pd.DataFrame([[m5.open_time.iloc[0], m5.close_time.iloc[-1], m5.open.iloc[0],
                       m5.high.max(), m5.low.min(), m5.close.iloc[-1]]], columns=COLS)
    assert compare_m5(m5, y)["mismatched_ohlc"] == 0
    y.loc[0, "high"] += 1
    assert compare_m5(m5, y)["mismatched_ohlc"] == 1
    assert compare_m5(m5.iloc[:-1], y)["complete_m1_buckets"] == 0


def test_end_to_end_parquet_is_read_only(tmp_path):
    x = make_session("2025-07-07")
    h = tmp_path / "history"
    p1 = h / "bars" / "XAUUSD" / "M1" / "2025-07.parquet"
    p5 = h / "bars" / "XAUUSD" / "M5" / "2025-07.parquet"
    p1.parent.mkdir(parents=True)
    p5.parent.mkdir(parents=True)
    x.to_parquet(p1, index=False)
    m5 = x.assign(bucket=x.open_time//300*300).groupby("bucket").agg(
        open_time=("open_time", "first"), close_time=("close_time", "last"),
        open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
    m5.to_parquet(p5, index=False)
    before = [p.read_bytes() for p in (p1, p5)]
    result = run(h, tmp_path / "reports")
    assert result["total"]["sessions"] == 1
    assert result["data"]["cross_timeframe"]["mismatched_ohlc"] == 0
    assert result["partitions"]["2026_JAN_JUL_EXPOSED"]["sessions"] == 0
    assert [p.read_bytes() for p in (p1, p5)] == before
    assert (tmp_path / "reports" / "report.json").is_file()
