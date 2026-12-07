"""Fase 1: Inventario histórico, construcción causal de H4 y partición cronológica estricta."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from nanoliquidity.history_downloader import HistoryWarehouse
from nanoliquidity.time_utils import TIMEFRAME_SECONDS, TZ_NY, UTC, utc_to_mt5_server_dt


# Ventanas cronológicas predefinidas (aislamiento estricto)
# 2024-02-07 es el inicio real conjunto M1 de XAUUSD y NAS100; dejamos 8 días de warmup (hasta 2024-02-15)
RESEARCH_START_UTC = int(datetime(2024, 2, 15, 0, 0, tzinfo=UTC).timestamp())
RESEARCH_END_UTC = int(datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC).timestamp())

# Validación reservada totalmente virgen (pre-agosto 2026)
HOLDOUT_START_UTC = int(datetime(2026, 1, 1, 0, 0, tzinfo=UTC).timestamp())
HOLDOUT_END_UTC = int(datetime(2026, 7, 31, 23, 59, 59, tzinfo=UTC).timestamp())

# Ventana diagnóstica de ticks Bid/Ask (ya expuesta en evaluaciones V1.0/V1.1, NO usar para selección)
TICK_DIAG_START_UTC = int(datetime(2026, 8, 28, 13, 21, 26, tzinfo=UTC).timestamp())
TICK_DIAG_END_UTC = int(datetime(2026, 12, 4, 21, 55, 0, tzinfo=UTC).timestamp())

# Ventana extendida M5/M15/H1/H4 (2018-2023 completas, excluyendo 2014-2016 incompletas)
EXTENDED_START_UTC = int(datetime(2018, 1, 1, 0, 0, tzinfo=UTC).timestamp())
EXTENDED_END_UTC = int(datetime(2023, 12, 31, 23, 59, 59, tzinfo=UTC).timestamp())


def build_causal_h4_from_h1(df_h1: pd.DataFrame) -> pd.DataFrame:
    """Construye velas H4 causalmente desde velas H1 cerradas alineadas a horario servidor MT5 (bloques 4h desde 00:00 servidor).

    Regla estricta sin lookahead:
    - Cada barra H4 hereda su ventana del reloj de servidor Pepperstone (block_start = floor(srv_ts / 14400) * 14400).
    - `confirmed_at_utc` = último `close_time` de sus barras H1 constituyentes (`open_time` inicial -> `close_time` final).
    - `complete` = True si posee todas las H1 esperadas (o >=3 en cierres anticipados / aperturas); se conservan ambos flags.
    """
    if df_h1.empty:
        return pd.DataFrame(
            columns=["open_time", "close_time", "confirmed_at_utc", "open", "high", "low", "close", "tick_volume", "spread", "h1_count", "is_complete"]
        )

    df = df_h1.sort_values("open_time").drop_duplicates(subset=["open_time"]).reset_index(drop=True)
    # Vectorizamos obtención de bucket H4 usando hora de servidor MT5 (UTC -> server_dt)
    opens = df["open_time"].to_numpy(dtype="int64")
    srv_epochs = np.array(
        [int(utc_to_mt5_server_dt(datetime.fromtimestamp(int(t), tz=UTC)).timestamp()) for t in opens],
        dtype="int64",
    )
    bucket_srv = (srv_epochs // 14400) * 14400

    df["_bucket"] = bucket_srv
    grouped = (
        df.groupby("_bucket", sort=True)
        .agg(
            open_time=("open_time", "first"),
            close_time=("close_time", "last"),
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            tick_volume=("tick_volume", "sum"),
            spread=("spread", "median"),
            h1_count=("open_time", "count"),
        )
        .reset_index(drop=True)
    )
    grouped["confirmed_at_utc"] = grouped["close_time"].astype("int64")
    # En un bloque estándar de 4 horas hay 4 barras H1 cerradas; 2-3 pueden ocurrir en transición apertura/cierre de sesión
    grouped["is_complete"] = grouped["h1_count"] >= 3
    grouped["spread"] = grouped["spread"].round().astype("int64")
    return grouped


def audit_historical_inventory(wh: HistoryWarehouse, out_dir: Path) -> dict[str, Any]:
    """Audita cobertura anual/mensual, huecos y calidad por símbolo/temporalidad incluyendo H4 causal."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cov = wh.get_cached_coverage(recompute_if_empty=False)

    inventory: dict[str, Any] = {
        "generated_utc": datetime.now(tz=UTC).isoformat(),
        "manifest_summary": cov.integrity_summary,
        "joint_m1_period": cov.joint_m1_bar_period,
        "joint_high_fidelity_ticks_period": cov.joint_high_fidelity_period,
        "partitions": {
            "RESEARCH": {
                "start_utc": RESEARCH_START_UTC,
                "end_utc": RESEARCH_END_UTC,
                "start_iso": datetime.fromtimestamp(RESEARCH_START_UTC, tz=UTC).isoformat(),
                "end_iso": datetime.fromtimestamp(RESEARCH_END_UTC, tz=UTC).isoformat(),
                "description": "Muestra de investigación principal M1/M5/M15/H1/H4 (pre-2026).",
            },
            "RESERVED_HOLDOUT": {
                "start_utc": HOLDOUT_START_UTC,
                "end_utc": HOLDOUT_END_UTC,
                "start_iso": datetime.fromtimestamp(HOLDOUT_START_UTC, tz=UTC).isoformat(),
                "end_iso": datetime.fromtimestamp(HOLDOUT_END_UTC, tz=UTC).isoformat(),
                "description": "Validación reservada fuera de muestra (ene-jul 2026), bloqueada para selección de parámetros.",
            },
            "EXPOSED_TICK_DIAGNOSTIC": {
                "start_utc": TICK_DIAG_START_UTC,
                "end_utc": TICK_DIAG_END_UTC,
                "start_iso": datetime.fromtimestamp(TICK_DIAG_START_UTC, tz=UTC).isoformat(),
                "end_iso": datetime.fromtimestamp(TICK_DIAG_END_UTC, tz=UTC).isoformat(),
                "description": "Ventana ago-dic 2026 previamente expuesta en V1.0/V1.1; usada exclusivamente para calibrar ticks Bid/Ask vs ambigüedad OHLC.",
            },
            "EXTENDED_MACRO_M5_H4": {
                "start_utc": EXTENDED_START_UTC,
                "end_utc": EXTENDED_END_UTC,
                "start_iso": datetime.fromtimestamp(EXTENDED_START_UTC, tz=UTC).isoformat(),
                "end_iso": datetime.fromtimestamp(EXTENDED_END_UTC, tz=UTC).isoformat(),
                "description": "Histórico verificable M5-H4 (2018-2023), excluyendo 2014-2016 incompletos.",
            },
        },
        "symbols": {},
        "annual_rows": [],
    }

    for sym in ("XAUUSD", "NAS100"):
        sym_info: dict[str, Any] = {}
        for tf in ("M1", "M5", "M15", "H1"):
            df = wh.load_bars_df(sym, tf)
            item_meta = next((it for it in cov.items if it["asset"] == sym and it["kind"] == tf), {})
            if df.empty:
                sym_info[tf] = {"rows": 0}
                continue
            dt_series = pd.to_datetime(df["open_time"], unit="s", utc=True)
            df["year"] = dt_series.dt.year
            by_year = df.groupby("year").size().to_dict()
            for y, cnt in by_year.items():
                inventory["annual_rows"].append({"symbol": sym, "timeframe": tf, "year": int(y), "rows": int(cnt)})

            # Clasificación verificable vs incompleta por año (<50% filas típicas o <20 días activos)
            typical = {"M1": 250_000, "M5": 60_000, "M15": 20_000, "H1": 5_000}[tf]
            full_years = [int(y) for y, c in by_year.items() if c >= typical]
            partial_years = {int(y): int(c) for y, c in by_year.items() if c < typical}

            sym_info[tf] = {
                "rows": int(len(df)),
                "earliest_utc": int(df["open_time"].iloc[0]),
                "latest_utc": int(df["close_time"].iloc[-1]),
                "earliest_iso": datetime.fromtimestamp(int(df["open_time"].iloc[0]), tz=UTC).isoformat(),
                "latest_iso": datetime.fromtimestamp(int(df["close_time"].iloc[-1]), tz=UTC).isoformat(),
                "gap_count_manifest": int(item_meta.get("gap_count") or 0),
                "confirmed_gaps": int(item_meta.get("confirmed_gaps") or 0),
                "unknown_gaps": int(item_meta.get("unknown_gaps") or 0),
                "verifiable_full_years": full_years,
                "incomplete_or_partial_years": partial_years,
            }

            if tf == "H1":
                h4_df = build_causal_h4_from_h1(df)
                sym_info["H4_CAUSAL"] = {
                    "rows": int(len(h4_df)),
                    "complete_rows": int(h4_df["is_complete"].sum()),
                    "earliest_iso": datetime.fromtimestamp(int(h4_df["open_time"].iloc[0]), tz=UTC).isoformat(),
                    "latest_iso": datetime.fromtimestamp(int(h4_df["close_time"].iloc[-1]), tz=UTC).isoformat(),
                    "construction": "Causal desde H1 cerradas alineadas al servidor MT5; confirmed_at_utc = close_time última H1 del bloque.",
                }

        tick_meta = next((it for it in cov.items if it["asset"] == sym and it["kind"] == "TICKS"), {})
        sym_info["TICKS"] = {
            "rows": int(tick_meta.get("total_rows") or 0),
            "earliest_utc": tick_meta.get("earliest_utc"),
            "latest_utc": tick_meta.get("latest_utc"),
            "gap_count": int(tick_meta.get("gap_count") or 0),
            "status": tick_meta.get("status"),
            "audit": tick_meta.get("audit") or {},
        }
        inventory["symbols"][sym] = sym_info

    (out_dir / "inventory_summary.json").write_text(json.dumps(inventory, indent=2, ensure_ascii=False), encoding="utf-8")
    pd.DataFrame(inventory["annual_rows"]).to_csv(out_dir / "inventory_annual.csv", index=False)
    return inventory
