"""Análisis suplementario causal sobre eventos ya medidos (calendario USD, confluencias, penetraciones y contexto macro 2018-2026)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from nanoliquidity.history_downloader import HistoryWarehouse
from research.phase1_inventory import RESEARCH_START_UTC, TICK_DIAG_END_UTC, EXTENDED_START_UTC
from research.phase6_stats import summarize_group

BASE_DIR = Path(r"C:\NanoLabs\NanoLiquidity")
OUT_DIR = BASE_DIR / "research" / "outputs"


def _tag_usd_high_news(df: pd.DataFrame, high_ts: np.ndarray, window_sec: int = 1800) -> pd.Series:
    if df.empty or len(high_ts) == 0:
        return pd.Series(["NO_HIGH_USD_NEWS"] * len(df), index=df.index)
    entry_ts = df["entry_utc"].to_numpy(dtype="int64")
    idx = np.searchsorted(high_ts, entry_ts, side="left")
    near = np.zeros(len(entry_ts), dtype=bool)
    mask_r = idx < len(high_ts)
    near[mask_r] |= np.abs(high_ts[idx[mask_r]] - entry_ts[mask_r]) <= window_sec
    mask_l = idx > 0
    near[mask_l] |= np.abs(high_ts[idx[mask_l] - 1] - entry_ts[mask_l]) <= window_sec
    return pd.Series(np.where(near, "USD_HIGH_NEWS_30M", "NO_HIGH_USD_NEWS"), index=df.index)


def _confluence_bucket(s: pd.Series) -> pd.Series:
    arr = s.to_numpy(dtype="int64")
    out = np.where(arr == 0, "0", np.where(arr <= 2, "1-2", np.where(arr <= 4, "3-4", "5+")))
    return pd.Series(out, index=s.index)


def _penetration_bucket(s: pd.Series) -> pd.Series:
    arr = s.to_numpy(dtype="int64")
    return pd.Series(np.where(arr == 0, "0_PENS", "1+_PENS"), index=s.index)


def _group_csv(df: pd.DataFrame, cols: list[str], out_path: Path) -> pd.DataFrame:
    total_days = max(1, int(df["entry_date_utc"].nunique())) if not df.empty else 1
    rows: list[dict[str, Any]] = []
    for keys, grp in df.groupby(cols, dropna=False, sort=True):
        if not isinstance(keys, tuple):
            keys = (keys,)
        meta = {c: v for c, v in zip(cols, keys)}
        meta.update(summarize_group(grp, total_trading_days=total_days))
        rows.append(meta)
    tdf = pd.DataFrame(rows)
    tdf.to_csv(out_path, index=False)
    return tdf


def _compute_annual_macro_regime(wh: HistoryWarehouse, out_path: Path) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for sym in ("XAUUSD", "NAS100"):
        df_h1 = wh.load_bars_df(sym, "H1", EXTENDED_START_UTC - 30 * 86400, TICK_DIAG_END_UTC + 86400)
        if df_h1.empty:
            continue
        df_h1 = df_h1.sort_values("open_time").drop_duplicates("open_time").reset_index(drop=True)
        dt = pd.to_datetime(df_h1["open_time"], unit="s", utc=True)
        df_h1["year"] = dt.dt.year
        tr = np.maximum(
            df_h1["high"] - df_h1["low"],
            np.maximum(
                np.abs(df_h1["high"] - df_h1["close"].shift(1)),
                np.abs(df_h1["low"] - df_h1["close"].shift(1)),
            ),
        )
        df_h1["atr14"] = pd.Series(tr).rolling(14, min_periods=14).mean()
        for yr, grp in df_h1.groupby("year"):
            if int(yr) < 2018:
                continue
            o0 = float(grp["open"].iloc[0])
            c1 = float(grp["close"].iloc[-1])
            ret_pct = ((c1 - o0) / o0) * 100.0 if o0 > 0 else 0.0
            rows.append(
                {
                    "symbol": sym,
                    "year": int(yr),
                    "h1_bars": int(len(grp)),
                    "open_px": round(o0, 2),
                    "close_px": round(c1, 2),
                    "annual_return_pct": round(ret_pct, 2),
                    "median_h1_atr14_pts": round(float(grp["atr14"].median()), 3),
                    "p90_h1_atr14_pts": round(float(grp["atr14"].quantile(0.9)), 3),
                }
            )
    mdf = pd.DataFrame(rows)
    mdf.to_csv(out_path, index=False)
    return mdf


def main() -> None:
    wh = HistoryWarehouse(BASE_DIR / "data" / "history")
    cal_files = sorted(wh.cal_dir.glob("*.parquet"))
    cal_df = pd.concat([pd.read_parquet(f) for f in cal_files], ignore_index=True) if cal_files else pd.DataFrame()
    if not cal_df.empty:
        high_df = cal_df[
            (cal_df["currency"].astype(str).str.upper() == "USD")
            & (cal_df["impact"].astype(str).str.upper() == "HIGH")
        ]
        high_ts = np.sort(high_df["event_utc"].dropna().to_numpy(dtype="int64"))
    else:
        high_ts = np.array([], dtype="int64")

    res_df = pd.read_parquet(OUT_DIR / "events_research.parquet")
    hold_df = pd.read_parquet(OUT_DIR / "events_reserved_holdout.parquet")

    for tag, d in (("research", res_df), ("holdout", hold_df)):
        d["usd_news_window"] = _tag_usd_high_news(d, high_ts, window_sec=1800)
        d["confluence_bucket"] = _confluence_bucket(d["confluences_count"])
        d["penetration_bucket"] = _penetration_bucket(d["prev_penetrations"])
        _group_csv(d, ["symbol", "scenario", "usd_news_window"], OUT_DIR / f"{tag}_by_usd_news.csv")
        _group_csv(d, ["symbol", "scenario", "confluence_bucket"], OUT_DIR / f"{tag}_by_confluence.csv")
        _group_csv(d, ["symbol", "scenario", "level_category"], OUT_DIR / f"{tag}_by_level_category.csv")
        _group_csv(d, ["symbol", "scenario", "penetration_bucket"], OUT_DIR / f"{tag}_by_prev_penetrations.csv")

    macro_df = _compute_annual_macro_regime(wh, OUT_DIR / "annual_macro_regime_2018_2026.csv")
    print("Done supplemental stats. High-impact USD events:", len(high_ts))
    print(macro_df.to_string(index=False))


if __name__ == "__main__":
    main()
