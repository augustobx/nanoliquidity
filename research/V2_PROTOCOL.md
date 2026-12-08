# NanoLiquidity 2.0 — Research reset (2026-12-08)

## Frozen baseline

- Baseline commit: a59a3d20a506c58590a6175811805c5bb3e5d558.
- Restoration branch: archive/v1.3.2-final.
- Previous experimental result: run bt_20261207_230308_eda68b; 25 trades, 4 wins, -243.77 USD, PF 0.385, 86 operational days; minimum planned RR 2.0. Do not reuse as evidence of future performance.
- Preserve local historical Parquet, SQLite and configuration. No changes to operational code, broker, strategy selection or order permissions in this PR.

## Exclusions — do not repeat failed studies

Read research/INFORME_INVESTIGACION.md and research/candidates_audit/INFORME_AUDITORIA_CANDIDATOS.md. Generic bounce, breakout retest, sweep/reclaim, breakout continuation, adapted Noise Area and the two corrected H1/daily-level candidates did not establish a positive robust net edge. The entire 2024–2026 historical period already inspected is EXPOSED, including January–July 2026. V1.3 SMC is frozen, not promoted. Do not relabel an old holdout as untouched.

## Gate 0: independent data and engine certification

The first diagnostic reads raw XAUUSD M1 and M5 Parquet without HistoryWarehouse (which deduplicates before returning). It checks timestamp alignment/duration, invalid OHLC, duplicate timestamps, discontinuities, and aggregate agreement for complete M1 buckets vs M5. No gap is declared a market closure by assumption. Missing or contradictory data are reported, not repaired. This is an initial integrity screen, not complete certification.

Remaining before strategy promotion:
- raw tick Bid/Ask ordering and coverage, symbol specs/costs by date;
- independent replay of representative BUY/SELL, gap, SL/TP and limit/cancellation cases against the existing VirtualBrokerGateway;
- review session/calendar boundaries, strict H4 construction, level consolidation and excursion reporting;
- documented execution equivalence and independent tests. Do not build a second production simulator.

## Candidate 001 — GLD R5 -> R13 temporal momentum transfer test

Source: Xu, Bouri, Saeed and Wen (2020), *Intraday return predictability: Evidence from commodity ETFs and their related volatility indices*, Resources Policy 69, 101830.
https://doi.org/10.1016/j.resourpol.2020.101830
https://pmc.ncbi.nlm.nih.gov/articles/PMC7480318/

Tables 2, 4 and 8: GLD fifth half-hour predictor has in-sample slope 0.0436 (t=3.03), R-squared 0.49%; OOS predictive R-squared 0.26%. The timing payoff t-statistic is only 1.23, with 53% success. Predictive evidence is weak and not proof of net profitability. GLD is an ETF, not XAUUSD.

Exact source-inspired hypothesis, frozen before running on our data:
- America/New_York timezone, weekdays; complete 09:30–16:00 observed M1 session required for retrospective comparison.
- Predictor: fifth half-hour 11:30–12:00 NY. Direction sign of its price change; zero -> no observation traded (explicit difference from article's tie convention).
- Response: signed movement 15:30–16:00 NY. M1 first open and last close are price proxies; simple basis-point returns rather than exact paper log returns. One observation per day. No stops, TP, filters, or parameter search.
- Sample 2024-02-15 through 2026-12-07 inclusive NY. Chronological reporting in three EXPOSED groups, not an OOS certification.
- Report always-long benchmark on same nonzero signal days, gross returns, break-even round-trip costs, and hypothetical costs 1/2/5/10 bps. These are scenarios, not estimated actual fees or verified fills.
- The full-session requirement is retrospective sample quality control, not a causal execution filter. Holidays/early closes require independent calendar classification before implementation.
- Candidate status: EXPLORATORY. Maximum one event per day; this is a baseline test, not a way to satisfy the previous 4–8/day goal.
- If mean signed gross return is nonpositive or no material benefit over the same-day benchmark, archive without tuning hours or inventing filters. A positive result alone is insufficient. Require real tick validation, block uncertainty, documented costs and a genuinely independent prospective period before promotion.

Additional counterevidence: *Performance of intraday technical trading in China's gold market*, https://www.sciencedirect.com/science/article/pii/S1042443121001876). Its reported conclusion cautions against persistent net OOS technical-rule profitability after data snooping and costs.

## Run

From repository root with installed numpy/pandas/pyarrow:

    python -m research.v2_reset --history data/history --output data/research_v2

Read-only input. Outputs report.json and session_observations.csv under data/research_v2 (ignored by Git). No terminal MT5, no downloads, no trade orders, no backtest database changes. Submit both files for assessment. Do not promote anything solely from this output.

## Promotion policy

A later candidate needs source rules and adaptation boundaries recorded before results, at least 300 observations/trades as a target (not statistical proof), positive net expectancy and PF >= 1.30 as initial screening thresholds, uncertainty assessed in blocks of days, cost stress, drawdown <=10% at normalized risk, sufficient independent validation and no dependence on a handful of outliers. No forced frequency or profit target. No LIVE/DEMO activation by this research branch.
