"""Read-only XAUUSD research gate. Does not import or execute the trading engine."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import numpy as np
import pandas as pd

COLS = ["open_time", "close_time", "open", "high", "low", "close"]
PRICE = ["open", "high", "low", "close"]
NY = "America/New_York"
START = "2024-02-15"
CUTOFF = "2026-12-08"


def raw_bars(folder: Path) -> pd.DataFrame:
    files = sorted(folder.glob("*.parquet"))
    if not files:
        raise FileNotFoundError(f"No hay Parquet: {folder}")
    return pd.concat([pd.read_parquet(f, columns=COLS) for f in files], ignore_index=True)


def audit_bars(raw: pd.DataFrame, seconds: int):
    """No silently repair data. Exclude every row sharing a duplicate timestamp."""
    x = raw[COLS].apply(pd.to_numeric, errors="coerce")
    finite = np.isfinite(x.to_numpy(dtype=float)).all(axis=1)
    duplicate = x["open_time"].duplicated(keep=False)
    valid = finite & (x.open_time % seconds == 0) & (x.close_time == x.open_time + seconds)
    valid &= (x[PRICE].min(axis=1) > 0)
    valid &= (x.high >= x[["open", "close", "low"]].max(axis=1))
    valid &= (x.low <= x[["open", "close", "high"]].min(axis=1))
    clean = x.loc[valid & ~duplicate].sort_values("open_time").copy()
    clean[["open_time", "close_time"]] = clean[["open_time", "close_time"]].astype("int64")
    gaps = clean.open_time.diff().dropna()
    return clean, {
        "raw_rows": int(len(x)), "invalid_rows": int((~valid).sum()),
        "duplicate_timestamp_rows": int(duplicate.sum()),
        "clean_rows": int(len(clean)),
        "first_utc": int(clean.open_time.iloc[0]) if len(clean) else None,
        "last_utc": int(clean.close_time.iloc[-1]) if len(clean) else None,
        "observed_time_gaps": int((gaps > seconds).sum()),
        "gap_note": "Includes market closures; does not establish missing tradable data.",
    }


def compare_m5(m1, m5, tolerance=1e-6):
    """Compare only buckets with all five distinct, aligned, valid M1 bars."""
    y = m1.assign(bucket=m1.open_time // 300 * 300)
    y = y.groupby("bucket").agg(n=("open_time", "size"), open=("open", "first"),
                                 high=("high", "max"), low=("low", "min"),
                                 close=("close", "last"))
    y = y.loc[y.n == 5, PRICE]
    z = y.join(m5.set_index("open_time")[PRICE], how="inner", lsuffix="_m1", rsuffix="_m5")
    bad = np.zeros(len(z), dtype=bool)
    for c in PRICE:
        bad |= np.abs(z[c + "_m1"] - z[c + "_m5"]).to_numpy() > tolerance
    return {"complete_m1_buckets": len(y), "matched_m5": len(z),
            "unmatched_complete_buckets": len(y)-len(z), "mismatched_ohlc": int(bad.sum()),
            "mismatch_examples_utc": [int(t) for t in z.index[bad][:20]],
            "absolute_price_tolerance": tolerance}


def scan_sessions(m1, cutoff=CUTOFF):
    """Fixed hypothesis: sign of 11:30–12:00 NY return vs 15:30–16:00 NY.
    Uses only complete 390-minute weekday sessions as an explicit retrospective
    research sample. This is NOT an execution rule or a profitability backtest.
    """
    x = m1.copy()
    ts = pd.to_datetime(x.open_time, unit="s", utc=True).dt.tz_convert(NY)
    x["day"] = ts.dt.strftime("%Y-%m-%d")
    x["minute"] = ts.dt.hour * 60 + ts.dt.minute
    x = x.loc[(ts.dt.weekday < 5) & (x.day >= START) & (x.day < cutoff) &
              (x.minute >= 570) & (x.minute < 960)]
    rows, rejected = [], []
    for day, d in x.groupby("day", sort=True):
        if d.minute.tolist() != list(range(570, 960)):
            rejected.append({"day": day, "valid_minutes": len(d), "reason": "INCOMPLETE_RTH"})
            continue
        d = d.set_index("minute")
        a = float(d.loc[690, "open"])
        b = float(d.loc[719, "close"])
        p = float(d.loc[930, "open"])
        q = float(d.loc[959, "close"])
        signal = int(np.sign(b - a))
        gross = signal * (q - p) / p * 10000.0
        rows.append({"day": day, "direction": signal, "predictor_bps": (b-a)/a*10000.0,
                     "late_return_bps": (q-p)/p*10000.0, "signed_gross_bps": gross})
    # Days entirely absent are not silently counted as complete or as market holidays.
    return pd.DataFrame(rows, columns=["day", "direction", "predictor_bps",
                        "late_return_bps", "signed_gross_bps"]), rejected


def summarize(rows):
    traded = rows.loc[rows.direction != 0]
    v = traded["signed_gross_bps"].to_numpy(dtype=float)
    bench = traded["late_return_bps"].to_numpy(dtype=float)
    return {"sessions": int(len(rows)), "nonzero_signals": int(len(v)),
            "gross_mean_bps": float(v.mean()) if len(v) else None,
            "gross_positive_fraction": float((v > 0).mean()) if len(v) else None,
            "always_long_same_days_mean_bps": float(bench.mean()) if len(bench) else None,
            "mean_increment_vs_always_long_bps": float((v-bench).mean()) if len(v) else None,
            "profit_factor_sensitivity": {str(c): (float((v-c)[v-c>0].sum() / -(v-c)[v-c<0].sum())
                                            if (v-c<0).any() else None) for c in (0, 1, 2, 5, 10)},
            "gross_break_even_roundtrip_cost_bps": float(v.mean()) if len(v) else None,
            "net_mean_sensitivity_bps": {str(c): float(v.mean()-c) if len(v) else None
                                         for c in (1, 2, 5, 10)},
            "status": "EXPLORATORY_EXPOSED_NOT_APPROVED"}


def run(history: Path, output: Path):
    m1, q1 = audit_bars(raw_bars(history / "bars" / "XAUUSD" / "M1"), 60)
    m5, q5 = audit_bars(raw_bars(history / "bars" / "XAUUSD" / "M5"), 300)
    rows, rejected = scan_sessions(m1)
    dates = pd.date_range(rows.day.min(), rows.day.max(), freq="B").strftime("%Y-%m-%d") if len(rows) else []
    observed = set(rows.day) | {r["day"] for r in rejected}
    absent = [d for d in dates if d not in observed]
    partitions = {"2024_2025_EXPOSED": rows.day < "2026-01-01",
                  "2026_JAN_JUL_EXPOSED": (rows.day >= "2026-01-01") & (rows.day < "2026-08-01"),
                  "2026_AUG_DEC_EXPOSED": rows.day >= "2026-08-01"}
    report = {
        "research_id": "GLD_R5_R13_CFD_TRANSFER_V1", "source": "10.1016/j.resourpol.2020.101830",
        "scope": "XAUUSD Pepperstone M1 bid OHLC; fixed NY times; no trading",
        "start_inclusive_ny": START, "cutoff_exclusive_ny": CUTOFF,
        "data": {"M1": q1, "M5": q5, "cross_timeframe": compare_m5(m1, m5),
                 "partial_observed_sessions": rejected, "absent_weekdays_unclassified": absent},
        "partitions": {k: summarize(rows.loc[mask]) for k, mask in partitions.items()},
        "total": summarize(rows),
        "limitations": ["All historical partitions exposed; no fresh holdout.",
                        "Close/open prices are proxies, not verified fills.",
                        "Costs are sensitivity scenarios, not measured historical spread/commission.",
                        "Session completeness is retrospective; missing sessions and early closes are not live filters.",
                        "No tick audit, broker parity certification, or deployable strategy yet."],
    }
    output.mkdir(parents=True, exist_ok=True)
    rows.to_csv(output / "session_observations.csv", index=False)
    (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({"output": str(output), "total": report["total"],
                      "M1": q1, "M5": q5, "cross_timeframe": report["data"]["cross_timeframe"]}, indent=2))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, default=Path("data/history"))
    parser.add_argument("--output", type=Path, default=Path("data/research_v2"))
    args = parser.parse_args()
    run(args.history, args.output)
