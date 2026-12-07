"""Generación de gráficos diagnósticos de alta resolución para el informe de investigación NanoLiquidity."""

from __future__ import annotations

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

OUT_DIR = Path(r"C:\NanoLabs\NanoLiquidity\research\outputs")
CHART_DIR = OUT_DIR / "charts"

plt.rcParams.update(
    {
        "figure.facecolor": "#ffffff",
        "axes.facecolor": "#f8fafc",
        "axes.edgecolor": "#cbd5e1",
        "axes.grid": True,
        "grid.color": "#e2e8f0",
        "grid.linestyle": "--",
        "grid.linewidth": 0.7,
        "font.size": 10,
        "axes.titlesize": 12,
        "axes.titleweight": "bold",
    }
)

SCENARIO_LABELS = {
    "A_BOUNCE_SR": "A: Rebote S/R",
    "B_BREAKOUT_RETEST": "B: Break+Retest",
    "C_SWEEP_RECLAIM": "C: Sweep+Reclaim",
    "D_BREAKOUT_CONTINUATION": "D: Break Directo",
}


def chart_1_overall_expectancy() -> None:
    df = pd.read_csv(OUT_DIR / "research_overall.csv")
    fig, axes = plt.subplots(1, 2, figsize=(13, 5.2), sharey=True)
    ks = ["1_0r", "1_5r", "2_0r", "2_5r", "3_0r", "4_0r"]
    x_lbls = ["1.0R", "1.5R", "2.0R", "2.5R", "3.0R", "4.0R"]
    colors = ["#dc2626", "#f97316", "#2563eb", "#059669"]

    for ax, sym in zip(axes, ("XAUUSD", "NAS100")):
        sub = df[df["symbol"] == sym].sort_values("scenario")
        for idx, (_, row) in enumerate(sub.iterrows()):
            y = [float(row[f"exp_{k}_net"]) for k in ks]
            lbl = f"{SCENARIO_LABELS[row['scenario']]} (N={int(row['n_independent']):,})"
            ax.plot(x_lbls, y, marker="o", linewidth=2.2, color=colors[idx], label=lbl)
        ax.axhline(0.0, color="#0f172a", linewidth=1.2, linestyle="-")
        ax.set_title(f"{sym} — Esperanza Neta (R) en RESEARCH (2024-2025)")
        ax.set_xlabel("Objetivo R neto tras spread + comisión")
        ax.set_ylim(-0.24, 0.11)
        ax.legend(loc="upper right", ncol=2, fontsize=8.0, frameon=True)
    axes[0].set_ylabel("Esperanza neta por operación (R)")
    fig.suptitle("Evaluación Agregada de los 4 Escenarios (Sin Filtros)", fontsize=14, fontweight="bold")
    fig.tight_layout()
    fig.savefig(CHART_DIR / "01_expectancy_overall_by_scenario.png", dpi=160)
    plt.close(fig)


def chart_2_friction_vs_net() -> None:
    df = pd.read_csv(OUT_DIR / "research_overall.csv")
    fig, ax = plt.subplots(figsize=(11, 5.2))
    labels = [f"{r['symbol']}\n{SCENARIO_LABELS[r['scenario']]}" for _, r in df.iterrows()]
    x = np.arange(len(labels))
    w = 0.28
    cost = df["mean_spread_r"] + df["mean_comm_r"]
    net_2r = df["exp_2_0r_net"]
    implied_gross = net_2r + cost

    ax.bar(x - w, cost, width=w, color="#f59e0b", label="Fricción media (Spread + Comisión en R)")
    ax.bar(x, net_2r, width=w, color="#dc2626", label="Esperanza neta 2.0R (R)")
    ax.bar(x + w, implied_gross, width=w, color="#64748b", label="Edge bruto aproximado sin costos (R)")
    ax.axhline(0.0, color="#0f172a", linewidth=1.1)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=8.5)
    ax.set_ylabel("R por operación")
    ax.set_title("Impacto de la Fricción de Ejecución vs Edge Bruto Implícito (RESEARCH 2024-2025)")
    ax.legend(loc="upper right", fontsize=9)
    fig.tight_layout()
    fig.savefig(CHART_DIR / "02_friction_vs_implied_gross_2r.png", dpi=160)
    plt.close(fig)


def chart_3_level_categories_and_cb() -> None:
    df = pd.read_csv(OUT_DIR / "research_by_level_category.csv")
    fig, axes = plt.subplots(1, 2, figsize=(13.5, 5.5), sharey=True)
    cats = ["CHUNG_BELLOTTI", "M15_EQUAL_LEVELS", "M15_STRUCTURE", "SESSION", "H1_STRUCTURE", "H4_STRUCTURE", "DAILY"]
    cat_short = ["CB Replica", "M15 Equal", "M15 Swing", "Session", "H1 Swing", "H4 Swing", "Daily PDH/L"]

    for ax, scen in zip(axes, ("A_BOUNCE_SR", "D_BREAKOUT_CONTINUATION")):
        x = np.arange(len(cats))
        w = 0.36
        for i, (sym, col) in enumerate((("XAUUSD", "#d97706"), ("NAS100", "#2563eb"))):
            vals = []
            for c in cats:
                m = df[(df["symbol"] == sym) & (df["scenario"] == scen) & (df["level_category"] == c)]
                vals.append(float(m["exp_2_0r_net"].iloc[0]) if not m.empty else 0.0)
            ax.bar(x + (i - 0.5) * w, vals, width=w, color=col, label=sym)
        ax.axhline(0.0, color="#0f172a", linewidth=1.1)
        ax.set_xticks(x)
        ax.set_xticklabels(cat_short, rotation=25, ha="right", fontsize=9)
        ax.set_title(f"{SCENARIO_LABELS[scen]} — Esperanza 2.0R por Categoría")
        ax.legend(loc="lower right")
    axes[0].set_ylabel("Esperanza neta 2.0R (R)")
    fig.suptitle("Comparación por Origen de Nivel: Chung & Bellotti vs Estructura M15/H1/H4/Daily", fontsize=13.5, fontweight="bold")
    fig.tight_layout()
    fig.savefig(CHART_DIR / "03_level_categories_a_vs_d.png", dpi=160)
    plt.close(fig)


def chart_4_direction_regime_flip() -> None:
    res = pd.read_csv(OUT_DIR / "research_by_direction.csv")
    hold = pd.read_csv(OUT_DIR / "holdout_by_direction.csv")
    fig, axes = plt.subplots(1, 2, figsize=(13, 5.2), sharey=True)

    for ax, sym in zip(axes, ("XAUUSD", "NAS100")):
        scens = ["A_BOUNCE_SR", "B_BREAKOUT_RETEST", "C_SWEEP_RECLAIM", "D_BREAKOUT_CONTINUATION"]
        x = np.arange(len(scens))
        w = 0.19
        series = [
            ("RESEARCH BUY", res, "BUY", "#16a34a", -1.5),
            ("RESEARCH SELL", res, "SELL", "#ef4444", -0.5),
            ("HOLDOUT BUY", hold, "BUY", "#86efac", 0.5),
            ("HOLDOUT SELL", hold, "SELL", "#fca5a5", 1.5),
        ]
        for lbl, df_src, d_val, col, shift in series:
            vals = [
                float(df_src[(df_src["symbol"] == sym) & (df_src["scenario"] == s) & (df_src["direction"] == d_val)]["exp_2_0r_net"].iloc[0])
                for s in scens
            ]
            ax.bar(x + shift * w, vals, width=w, color=col, edgecolor="#334155", linewidth=0.5, label=lbl)
        ax.axhline(0.0, color="#0f172a", linewidth=1.1)
        ax.set_xticks(x)
        ax.set_xticklabels([SCENARIO_LABELS[s] for s in scens], rotation=18, ha="right", fontsize=9)
        ax.set_title(f"{sym} — Inversión Direccional RESEARCH vs HOLDOUT")
        ax.legend(loc="lower right", fontsize=8)
    axes[0].set_ylabel("Esperanza neta 2.0R (R)")
    fig.suptitle("Inestabilidad Direccional BUY vs SELL: 2024-2025 vs Ene-Jul 2026", fontsize=13.5, fontweight="bold")
    fig.tight_layout()
    fig.savefig(CHART_DIR / "04_direction_regime_flip_research_vs_holdout.png", dpi=160)
    plt.close(fig)


def chart_5_noise_area_and_sessions() -> None:
    na = pd.read_csv(OUT_DIR / "noise_area_standalone.csv")
    na_ctx = pd.read_csv(OUT_DIR / "research_by_noise_area.csv")
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5.0))

    # Left: Standalone Noise Area RESEARCH vs HOLDOUT vs TICK_DIAG
    parts = ["RESEARCH", "RESERVED_HOLDOUT", "EXPOSED_TICK_DIAGNOSTIC"]
    p_lbls = ["RESEARCH\n(2024-2025)", "HOLDOUT\n(Ene-Jul 2026)", "TICK DIAG\n(Ago-Dic 2026)"]
    x = np.arange(len(parts))
    w = 0.32
    for i, (sym, col) in enumerate((("XAUUSD", "#d97706"), ("NAS100", "#2563eb"))):
        vals = [float(na[(na["symbol"] == sym) & (na["partition"] == p)]["mean_net_r"].iloc[0]) for p in parts]
        ax1.bar(x + (i - 0.5) * w, vals, width=w, color=col, label=sym)
    ax1.axhline(0.0, color="#0f172a", linewidth=1.1)
    ax1.set_xticks(x)
    ax1.set_xticklabels(p_lbls, fontsize=9)
    ax1.set_ylabel("Esperanza neta media (R/trade)")
    ax1.set_title("Estrategia Standalone Noise Area (Sin VWAP real)")
    ax1.legend()

    # Right: Regime Filter on C & D in NAS100 & XAUUSD
    regs = ["OUTSIDE_RTH_OR_INIT", "INSIDE_NOISE", "MOMENTUM_ALIGNED"]
    reg_lbls = ["Fuera RTH / Init", "Dentro Noise Area", "Momentum Alineado"]
    x2 = np.arange(len(regs))
    w2 = 0.25
    combos = [
        ("NAS100", "C_SWEEP_RECLAIM", "NAS100 C (Sweep)", "#2563eb", -1),
        ("NAS100", "D_BREAKOUT_CONTINUATION", "NAS100 D (Break)", "#059669", 0),
        ("XAUUSD", "C_SWEEP_RECLAIM", "XAUUSD C (Sweep)", "#d97706", 1),
    ]
    for sym, sc, lbl, col, sh in combos:
        vals = [float(na_ctx[(na_ctx["symbol"] == sym) & (na_ctx["scenario"] == sc) & (na_ctx["noise_alignment"] == r)]["exp_2_0r_net"].iloc[0]) for r in regs]
        ax2.bar(x2 + sh * w2, vals, width=w2, color=col, label=lbl)
    ax2.axhline(0.0, color="#0f172a", linewidth=1.1)
    ax2.set_xticks(x2)
    ax2.set_xticklabels(reg_lbls, fontsize=9)
    ax2.set_ylabel("Esperanza neta 2.0R (R)")
    ax2.set_title("Efecto del Régimen Noise Area como Filtro (RESEARCH)")
    ax2.legend(fontsize=8.5)

    fig.suptitle("Estudio de Momentum Intradía (Zarattini, Aziz & Barbon)", fontsize=13.5, fontweight="bold")
    fig.tight_layout()
    fig.savefig(CHART_DIR / "05_noise_area_standalone_and_filter.png", dpi=160)
    plt.close(fig)


def chart_6_bounces_age_and_holdout() -> None:
    pb = pd.read_csv(OUT_DIR / "research_by_prev_bounces.csv")
    ag = pd.read_csv(OUT_DIR / "research_by_level_age.csv")
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5.0), sharey=True)

    buckets = ["0", "1", "2+"]
    x = np.arange(len(buckets))
    w = 0.25
    for i, (sym, sc, col) in enumerate((
        ("XAUUSD", "A_BOUNCE_SR", "#d97706"),
        ("NAS100", "A_BOUNCE_SR", "#2563eb"),
        ("XAUUSD", "B_BREAKOUT_RETEST", "#059669"),
    )):
        vals = [float(pb[(pb["symbol"] == sym) & (pb["scenario"] == sc) & (pb["prev_bounces_bucket"] == b)]["exp_2_0r_net"].iloc[0]) for b in buckets]
        ax1.bar(x + (i - 1) * w, vals, width=w, color=col, label=f"{sym} {SCENARIO_LABELS[sc]}")
    ax1.axhline(0.0, color="#0f172a", linewidth=1.1)
    ax1.set_xticks(x)
    ax1.set_xticklabels(["0 rebotes previos", "1 rebote previo", "2+ rebotes previos"])
    ax1.set_ylabel("Esperanza neta 2.0R (R)")
    ax1.set_title("Memoria de Nivel (Chung & Bellotti): Rebotes Previos")
    ax1.legend(fontsize=8.5)

    ages = ["<4h", "4-24h", "24-72h", ">72h"]
    x2 = np.arange(len(ages))
    for i, (sym, sc, col) in enumerate((
        ("XAUUSD", "A_BOUNCE_SR", "#d97706"),
        ("NAS100", "A_BOUNCE_SR", "#2563eb"),
        ("XAUUSD", "C_SWEEP_RECLAIM", "#7c3aed"),
    )):
        vals = [float(ag[(ag["symbol"] == sym) & (ag["scenario"] == sc) & (ag["age_bucket"] == a)]["exp_2_0r_net"].iloc[0]) for a in ages]
        ax2.bar(x2 + (i - 1) * w, vals, width=w, color=col, label=f"{sym} {SCENARIO_LABELS[sc]}")
    ax2.axhline(0.0, color="#0f172a", linewidth=1.1)
    ax2.set_xticks(x2)
    ax2.set_xticklabels(ages)
    ax2.set_title("Decaimiento por Antigüedad del Nivel")
    ax2.legend(fontsize=8.5)

    fig.suptitle("Comportamiento Temporal y Memoria de Soportes/Resistencias (RESEARCH)", fontsize=13.5, fontweight="bold")
    fig.tight_layout()
    fig.savefig(CHART_DIR / "06_prev_bounces_and_level_age.png", dpi=160)
    plt.close(fig)


def main() -> None:
    CHART_DIR.mkdir(parents=True, exist_ok=True)
    chart_1_overall_expectancy()
    chart_2_friction_vs_net()
    chart_3_level_categories_and_cb()
    chart_4_direction_regime_flip()
    chart_5_noise_area_and_sessions()
    chart_6_bounces_age_and_holdout()
    print("Generated 6 charts in", CHART_DIR)


if __name__ == "__main__":
    main()
