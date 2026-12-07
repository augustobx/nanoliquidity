"""Gráficos de velas M1, M5 y H1 representativos (ganadoras, perdedoras, cierres temporales y rechazadas) + comparativa."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as patches
import numpy as np
import pandas as pd

from nanoliquidity.time_utils import UTC

plt.rcParams.update(
    {
        "figure.facecolor": "#ffffff",
        "axes.facecolor": "#f8fafc",
        "axes.edgecolor": "#cbd5e1",
        "axes.grid": True,
        "grid.color": "#e2e8f0",
        "grid.linestyle": "--",
        "grid.linewidth": 0.6,
        "font.size": 9,
    }
)


def _draw_candles(ax: plt.Axes, df: pd.DataFrame, max_bars: int = 80) -> None:
    if df.empty:
        return
    sub = df.tail(max_bars).reset_index(drop=True)
    xs = np.arange(len(sub))
    for i, r in sub.iterrows():
        o, h, l, c = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
        col = "#16a34a" if c >= o else "#dc2626"
        ax.plot([i, i], [l, h], color=col, linewidth=0.9, zorder=2)
        body_lo = min(o, c)
        body_h = max(abs(c - o), (h - l) * 0.03 + 1e-6)
        rect = patches.Rectangle((i - 0.32, body_lo), 0.64, body_h, facecolor=col, edgecolor=col, linewidth=0.6, zorder=3)
        ax.add_patch(rect)
    step = max(1, len(sub) // 6)
    ticks = list(range(0, len(sub), step))
    lbls = [datetime.fromtimestamp(int(sub.loc[t, "open_time"]), tz=UTC).strftime("%m-%d\n%H:%M") for t in ticks]
    ax.set_xticks(ticks)
    ax.set_xticklabels(lbls, fontsize=7.5)
    ax.set_xlim(-0.8, len(sub) - 0.2)


def _opt_int(val: Any, default: int) -> int:
    if val is None or pd.isna(val):
        return default
    return int(float(val))


def plot_trade_multitimeframe(
    event_row: dict[str, Any],
    m1_df: pd.DataFrame,
    m5_df: pd.DataFrame,
    h1_df: pd.DataFrame,
    out_path: Path,
    title_prefix: str,
) -> None:
    """Genera gráfico de 3 paneles (H1, M5, M1) para una operación individual o rechazo causal."""
    sig_u = int(event_row["signal_utc"])
    ent_u = _opt_int(event_row.get("entry_utc"), sig_u)
    ext_u = _opt_int(event_row.get("exit_utc"), sig_u + 3600)
    lv_px = float(event_row["level_price"])
    zlo = float(event_row.get("zone_low", lv_px))
    zhi = float(event_row.get("zone_high", lv_px))
    sl_px = float(event_row.get("sl_price", lv_px))
    tp_px = event_row.get("tp_price")
    ent_px = event_row.get("entry_exec_px")

    fig, axes = plt.subplots(1, 3, figsize=(16.5, 5.2))

    # 1) H1 panel: [-48h, +12h]
    h1_sub = h1_df[(h1_df["open_time"] >= sig_u - 48 * 3600) & (h1_df["open_time"] <= max(ext_u, sig_u + 12 * 3600))].copy()
    _draw_candles(axes[0], h1_sub, max_bars=65)
    axes[0].axhspan(zlo, zhi, color="#f59e0b", alpha=0.18, label=f"Zona {event_row.get('level_type','')}")
    axes[0].axhline(lv_px, color="#d97706", linestyle="--", linewidth=1.1)
    if not h1_sub.empty:
        s_idx = int(np.searchsorted(h1_sub["open_time"].to_numpy(), sig_u, side="right")) - 1
        axes[0].axvline(max(0, s_idx), color="#2563eb", linestyle=":", linewidth=1.2, label="Señal")
    axes[0].set_title(f"H1 Estructura ({event_row.get('level_type','')}: {lv_px:.2f})")
    axes[0].legend(loc="best", fontsize=7.5)

    # 2) M5 panel: [-4h, min(+6h, exit+1h)]
    m5_end = min(sig_u + 12 * 3600, max(ext_u + 1800, sig_u + 4 * 3600))
    m5_sub = m5_df[(m5_df["open_time"] >= sig_u - 4 * 3600) & (m5_df["open_time"] <= m5_end)].copy()
    _draw_candles(axes[1], m5_sub, max_bars=85)
    axes[1].axhspan(zlo, zhi, color="#f59e0b", alpha=0.18)
    axes[1].axhline(sl_px, color="#dc2626", linestyle="--", linewidth=1.0, label=f"SL {sl_px:.2f}")
    if tp_px is not None and pd.notna(tp_px):
        axes[1].axhline(float(tp_px), color="#16a34a", linestyle="--", linewidth=1.0, label=f"TP 4R {float(tp_px):.2f}")
    if not m5_sub.empty:
        bo_u = _opt_int(event_row.get("breakout_m5_open_utc"), sig_u - 300)
        b_idx = int(np.searchsorted(m5_sub["open_time"].to_numpy(), bo_u, side="left"))
        if 0 <= b_idx < len(m5_sub):
            axes[1].axvline(b_idx, color="#7c3aed", linestyle=":", linewidth=1.3, label="Vela Ruptura M5")
    axes[1].set_title(f"M5 Ruptura (Coh={event_row.get('candle_dir_coherent', event_row.get('breakout_candle_coherent'))})")
    axes[1].legend(loc="best", fontsize=7.5)

    # 3) M1 panel: [sig_u - 25m, min(ext_u + 15m, sig_u + 150m)]
    m1_end = min(ent_u + 150 * 60, max(ext_u + 900, ent_u + 45 * 60))
    m1_sub = m1_df[(m1_df["open_time"] >= sig_u - 25 * 60) & (m1_df["open_time"] <= m1_end)].copy()
    _draw_candles(axes[2], m1_sub, max_bars=120)
    axes[2].axhspan(zlo, zhi, color="#f59e0b", alpha=0.15)
    axes[2].axhline(sl_px, color="#dc2626", linestyle="--", linewidth=1.1, label=f"SL {sl_px:.2f}")
    if ent_px is not None and pd.notna(ent_px):
        axes[2].axhline(float(ent_px), color="#2563eb", linestyle="-.", linewidth=1.0, label=f"Fill {float(ent_px):.2f}")
    if tp_px is not None and pd.notna(tp_px):
        axes[2].axhline(float(tp_px), color="#16a34a", linestyle="--", linewidth=1.1, label=f"TP {float(tp_px):.2f}")
    if not m1_sub.empty:
        m1_ot = m1_sub["open_time"].to_numpy()
        e_i = int(np.searchsorted(m1_ot, ent_u, side="left"))
        if 0 <= e_i < len(m1_sub) and ent_px is not None and pd.notna(ent_px):
            axes[2].scatter([e_i], [float(ent_px)], color="#2563eb", s=55, zorder=6, label="Entrada")
        if event_row.get("execution_status") == "EXECUTED" and pd.notna(event_row.get("exit_px")):
            x_i = int(np.searchsorted(m1_ot, ext_u, side="right")) - 1
            if 0 <= x_i < len(m1_sub):
                axes[2].scatter([x_i], [float(event_row["exit_px"])], color="#0f172a", marker="X", s=65, zorder=7, label=f"Salida {event_row.get('outcome_4r')}")
    out_val = event_row.get("outcome_4r")
    st_val = event_row.get("execution_status")
    rs_val = event_row.get("reason")
    if out_val is not None and pd.notna(out_val):
        m1_title = f"M1 Ejecución: {st_val} | {out_val}"
    elif st_val and rs_val and str(st_val) != str(rs_val):
        m1_title = f"M1 Ejecución: {st_val} | {rs_val}"
    else:
        m1_title = f"M1 Ejecución: {st_val or rs_val or ''}"
    axes[2].set_title(m1_title, fontsize=10.5)
    axes[2].legend(loc="best", fontsize=7.5)

    r_txt = f"R_net={event_row.get('r_net')}" if pd.notna(event_row.get("r_net")) else str(event_row.get("execution_status") or event_row.get("reason", ""))
    dt_str = datetime.fromtimestamp(sig_u, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
    fig.suptitle(
        f"{title_prefix} | {event_row.get('partition','')} | {event_row.get('direction','')} | {dt_str} | {r_txt}",
        fontsize=11.5,
        fontweight="bold",
    )
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def plot_before_vs_after_chart(comp_df: pd.DataFrame, out_path: Path) -> None:
    if comp_df.empty:
        return
    fig, axes = plt.subplots(1, 2, figsize=(13.5, 5.2), sharey=True)
    periods = ["RESEARCH_2024_2025", "HOLDOUT_ENE_JUL_2026", "TICK_DIAG_AGO_DIC_2026"]
    p_lbls = ["Feb 2024–Dic 2025\n(OHLC M1)", "Ene–Jul 2026\n(OHLC M1)", "Ago–Dic 2026\n(Ticks / OHLC)"]

    for ax, cand in zip(axes, ("CAND_A", "CAND_B")):
        sub = comp_df[comp_df["candidate"] == cand]
        x = np.arange(len(periods))
        w = 0.25
        series = [
            ("Antes (Investigación previa)", "before_exp_4r", "#94a3b8", -1),
            ("Corregido (Original abs body)", "after_orig_exp_r_net", "#2563eb", 0),
            ("Corregido (Vela coherente)", "after_coherent_exp_r_net", "#059669", 1),
        ]
        for lbl, col, color, sh in series:
            vals = []
            for p in periods:
                m = sub[sub["period"] == p]
                v = m[col].iloc[0] if (not m.empty and pd.notna(m[col].iloc[0])) else 0.0
                vals.append(float(v))
            ax.bar(x + sh * w, vals, width=w, color=color, label=lbl)
        ax.axhline(0.0, color="#0f172a", linewidth=1.1)
        ax.set_xticks(x)
        ax.set_xticklabels(p_lbls, fontsize=9)
        ax.set_title("Candidato A: Breakout H1 XAUUSD" if cand == "CAND_A" else "Candidato B: Retest Daily PDH/PDL XAUUSD")
        ax.legend(loc="best", fontsize=8)
    axes[0].set_ylabel("Esperanza neta por operación (R)")
    fig.suptitle("Impacto de las Correcciones Causales y de Ejecución (Antes vs Después)", fontsize=13.5, fontweight="bold")
    fig.tight_layout()
    fig.savefig(out_path, dpi=160)
    plt.close(fig)
