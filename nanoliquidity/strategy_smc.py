"""Estrategia SMC / ICT V1.3 — Implementación única compartida para XAUUSD y NAS100.

Modalidades servidas por este mismo núcleo estratégico:
- SMC_REVERSAL_ICT2022 (`XAUUSD_SMC_REVERSAL`, `NAS100_SMC_REVERSAL`)
- SMC_CONTINUATION_BOS_OB_FVG (`XAUUSD_SMC_CONTINUATION`, `NAS100_SMC_CONTINUATION`)

Transparencia metodológica:
- De fuentes ICT 2022 / Oukhouya et al. (2026): Barrido de liquidez externa -> MSS/BOS con desplazamiento ->
  FVG (3 velas) y OB (cuerpo de última vela contraria previa al desplazamiento) -> entrada limit en retroceso ->
  TP en liquidez externa (Draw on Liquidity) y registro de Premium/Discount.
- Decisiones mecánicas experimentales iniciales de NanoLiquidity (congeladas antes de simular):
  ATR(14) causal >= 1.0 ATR para desplazamiento, pivotes 2+2, máximo 6 velas M5 de barrido a MSS,
  3 velas M5 para FVG, 12 velas M5 de vigencia de orden limit, entrada al 50% del FVG o de la intersección OB∩FVG,
  RR neto mínimo 2.0R y filtro horario 09:30-16:00 NY en NAS100.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time
from typing import Any

from .clock import Clock, RealClock
from .liquidity import advance_smc_liquidity_after_bar, evaluate_causal_sweep
from .models import (
    Bar,
    ENGINE_VERSION,
    LevelStatus,
    LiquidityLevel,
    ModalityId,
    RejectionCode,
    SetupState,
    Side,
    StructureBias,
    ZoneStatus,
)
from .smc_core import (
    DealingRange,
    FairValueGap,
    OpeningGap,
    OrderBlock,
    SMCStructureContext,
    SMCStructureEvent,
    analyze_smc_structure,
    build_causal_h4_bars,
    classify_liquidity_inventory,
    compute_causal_atr,
    compute_dealing_range,
    detect_fvgs_in_bars,
    detect_opening_gaps_in_bars,
    detect_order_block_for_break,
    evaluate_displacement,
    update_zone_lifecycle,
)
from .time_utils import (
    TZ_NY,
    UTC,
    is_xauusd_active_session_session_name,
    us_known_early_close_ny,
    us_observed_holiday,
)


@dataclass
class SMCTransition:
    ts_utc: str
    symbol: str
    modality: str
    setup_id: str
    from_state: str
    to_state: str
    reason: str
    candles: list[dict[str, Any]]
    prices: dict[str, Any]
    decision_data: dict[str, Any]
    rejection_code: str = ""


@dataclass
class SMCSetup:
    setup_id: str
    modality: str
    setup_family: str  # SMC_REVERSAL_ICT2022 | SMC_CONTINUATION_BOS_OB_FVG
    symbol: str
    direction: Side
    state: SetupState
    source_level: LiquidityLevel | None = None
    sweep_bar: Bar | None = None
    sweep_extreme: float | None = None
    reclaim_bar: Bar | None = None
    break_event: SMCStructureEvent | None = None
    displacement_bar: Bar | None = None
    displacement_ratio: float = 0.0
    fvg: FairValueGap | None = None
    ob: OrderBlock | None = None
    dealing_range: DealingRange | None = None
    zone_selection_reason: str = ""
    entry_limit_price: float | None = None
    sl_price: float | None = None
    sl_audit: dict[str, Any] = field(default_factory=dict)
    h4_bias: str = StructureBias.INDETERMINATE.value
    h1_bias: str = StructureBias.INDETERMINATE.value
    m15_bias: str = StructureBias.INDETERMINATE.value
    session_name: str = ""
    stage_deadline_utc: int | None = None
    limit_expiry_utc: int | None = None
    order_ticket: int | None = None
    limit_emitted_utc: int | None = None
    shared_key: str = ""
    rejection_code: str = ""
    invalid_reason: str = ""
    created_utc: str = ""
    updated_utc: str = ""
    transitions: list[SMCTransition] = field(default_factory=list)

    def build_checklist(self, now_utc: int) -> list[dict[str, Any]]:
        rem_sec = max(0, int((self.limit_expiry_utc or self.stage_deadline_utc or now_utc) - now_utc))
        is_rev = self.setup_family == "SMC_REVERSAL_ICT2022"
        steps: list[dict[str, Any]] = []
        if is_rev:
            src_lbl = self.source_level.level_type if self.source_level else "—"
            steps.append({"step": "Liquidez externa barrida", "ok": self.sweep_bar is not None, "detail": f"{src_lbl} ext={self.sweep_extreme}"})
            steps.append({"step": "MSS confirmado en M5", "ok": self.break_event is not None, "detail": self.break_event.reason if self.break_event else "Esperando"})
        else:
            steps.append({"step": f"Contexto H1 ({self.h1_bias})", "ok": True, "detail": f"H4={self.h4_bias}, M15={self.m15_bias}"})
            steps.append({"step": "BOS confirmado en M5", "ok": self.break_event is not None, "detail": self.break_event.reason if self.break_event else "Esperando"})
        steps.append({"step": "Desplazamiento válido (>=1.0 ATR)", "ok": self.displacement_bar is not None, "detail": f"ATR x{self.displacement_ratio:.2f}" if self.displacement_bar else "Pendiente"})
        steps.append({"step": "FVG / Zona disponible", "ok": self.fvg is not None, "detail": self.zone_selection_reason or ("FVG listo" if self.fvg else "Buscando FVG")})
        steps.append({
            "step": f"Orden {self.direction.value} LIMIT",
            "ok": self.order_ticket is not None,
            "detail": f"@{self.entry_limit_price} · restante {rem_sec // 60}m {rem_sec % 60}s" if self.entry_limit_price else "Pendiente validación",
        })
        return steps


@dataclass
class SMCEntrySignal:
    setup: SMCSetup
    modality: str
    setup_family: str
    symbol: str
    direction: Side
    entry_limit_price: float
    sl_price: float
    sl_audit: dict[str, Any]
    expiry_utc: int
    h4_bias: str
    h1_bias: str
    m15_bias: str
    session_name: str
    human_reason: str


def is_smc_modality(modality_id: str) -> bool:
    return modality_id in (
        ModalityId.XAUUSD_SMC_REVERSAL.value,
        ModalityId.XAUUSD_SMC_CONTINUATION.value,
        ModalityId.NAS100_SMC_REVERSAL.value,
        ModalityId.NAS100_SMC_CONTINUATION.value,
    )


def check_smc_trading_window(
    symbol: str,
    now_utc: int,
    cfg: dict[str, Any],
    calendar_holidays: set[date] | None = None,
) -> tuple[bool, str]:
    """Valida ventanas horarias de entrada para SMC sin interrumpir posiciones ya abiertas."""
    if symbol == "XAUUSD":
        return True, "XAUUSD opera en todos los horarios negociables"
    smc_cfg = cfg.get("strategy_smc") or {}
    start_s = str(smc_cfg.get("nas100_entry_start_ny", "09:30"))
    end_s = str(smc_cfg.get("nas100_entry_end_ny", "16:00"))
    now_ny = datetime.fromtimestamp(now_utc, tz=UTC).astimezone(TZ_NY)
    d_ny = now_ny.date()
    if d_ny.weekday() >= 5:
        return False, "Fin de semana sin sesión NAS100"
    obs_hol = us_observed_holiday(d_ny)
    if (obs_hol is not None and obs_hol != "FIN_DE_SEMANA") or (calendar_holidays and d_ny in calendar_holidays):
        return False, f"Feriado sin sesión regular NAS100 ({obs_hol or 'CALENDARIO'})"
    early = us_known_early_close_ny(d_ny)
    if early and "NAS100" in early:
        end_s = min(end_s, str(early["NAS100"]))
    sh, sm = (int(x) for x in start_s.split(":"))
    eh, em = (int(x) for x in end_s.split(":"))
    t_now = now_ny.time()
    if dt_time(sh, sm) <= t_now < dt_time(eh, em):
        return True, f"Ventana activa NAS100 ({start_s}-{end_s} NY)"
    return False, f"Fuera de horario de entradas NAS100 ({start_s}-{end_s} NY; actual {t_now.strftime('%H:%M')} NY)"


def _snap_price(value: float, tick_size: float, up: bool = False) -> float:
    if tick_size <= 0:
        return value
    import math
    q = value / tick_size
    n = math.ceil(q - 1e-12) if up else math.floor(q + 1e-12)
    return round(n * tick_size, 6)


class SMCStrategyEngine:
    """Motor estructural unificado V1.3 para SMC Reversal (ICT 2022) y SMC Continuation (BOS+OB+FVG)."""

    def __init__(self, cfg: dict[str, Any], clock: Clock | None = None) -> None:
        self.cfg = cfg
        self.clock: Clock = clock or RealClock()
        self.active_setups: dict[str, SMCSetup] = {}
        self.consumed_level_ids: set[str] = set()
        self.consumed_break_ids: set[str] = set()
        self.emitted_shared_keys: set[str] = set()
        self.zones_by_sym: dict[str, dict[str, FairValueGap | OrderBlock]] = {"XAUUSD": {}, "NAS100": {}}
        self.last_m5_time: dict[str, int] = {"XAUUSD": 0, "NAS100": 0}
        self.last_structures: dict[tuple[str, str], SMCStructureContext] = {}
        self.last_dealing_ranges: dict[str, DealingRange | None] = {"XAUUSD": None, "NAS100": None}
        self._last_tf_sig: dict[str, tuple[int, int, int, int, int]] = {}
        self._last_opening_gaps: dict[str, list[dict[str, Any]]] = {"XAUUSD": [], "NAS100": []}
        self.perf_stats: dict[str, int] = {"htf_structures_ns": 0, "zone_updates_ns": 0}

    def _smc_cfg(self) -> dict[str, Any]:
        return self.cfg.get("strategy_smc") or {
            "atr_period": 14,
            "displacement_min_atr": 1.0,
            "pivot_left": 2,
            "pivot_right": 2,
            "min_net_rr": 2.0,
            "reversal_sweep_to_mss_bars": 6,
            "mss_to_fvg_bars": 3,
            "bos_to_fvg_bars": 3,
            "limit_expiry_m5_bars": 12,
            "zone_ttl_hours": 24,
            "fvg_entry_ratio": 0.5,
            "nas100_entry_start_ny": "09:30",
            "nas100_entry_end_ny": "16:00",
        }

    def _transition(
        self,
        setup: SMCSetup,
        new_state: SetupState,
        reason: str,
        candles: list[Bar] | None = None,
        prices: dict[str, Any] | None = None,
        decision_data: dict[str, Any] | None = None,
        rejection_code: str = "",
    ) -> SMCTransition:
        now_iso = self.clock.iso_now()
        if rejection_code:
            setup.rejection_code = rejection_code
        tr = SMCTransition(
            ts_utc=now_iso,
            symbol=setup.symbol,
            modality=setup.modality,
            setup_id=setup.setup_id,
            from_state=setup.state.value,
            to_state=new_state.value,
            reason=reason,
            candles=[
                {"tf": c.timeframe, "open_time": c.open_time, "close_time": c.close_time, "o": c.open, "h": c.high, "l": c.low, "c": c.close}
                for c in (candles or [])
            ],
            prices=prices or {},
            decision_data={
                **(decision_data or {}),
                "setup_family": setup.setup_family,
                "h4_bias": setup.h4_bias,
                "h1_bias": setup.h1_bias,
                "m15_bias": setup.m15_bias,
                "engine_version": ENGINE_VERSION,
            },
            rejection_code=rejection_code,
        )
        setup.state = new_state
        setup.updated_utc = now_iso
        setup.transitions.append(tr)
        return tr

    def _compute_sl(
        self,
        direction: Side,
        raw_extreme: float,
        tick_size: float,
        observed_spread_px: float,
        basis_note: str,
    ) -> tuple[float, dict[str, Any]]:
        buf_ticks = int(self.cfg["execution"]["sl_buffer_ticks"])
        buf_px = buf_ticks * tick_size
        spread_adj = max(0.0, float(observed_spread_px)) if direction == Side.SELL else 0.0
        raw_sl = (raw_extreme - buf_px) if direction == Side.BUY else (raw_extreme + buf_px + spread_adj)
        sl_final = _snap_price(raw_sl, tick_size, up=(direction == Side.SELL))
        return sl_final, {
            "basis": basis_note,
            "extreme_origin": raw_extreme,
            "spread_added": round(spread_adj, 6),
            "buffer_ticks": buf_ticks,
            "sl_before_margin": raw_extreme,
            "sl_final": sl_final,
            "sl_justification": f"{basis_note} ({raw_extreme}) + {buf_ticks} tick(s)" + (f" + spread Ask {spread_adj:.4f}" if spread_adj > 0 else ""),
        }

    def _session_label(self, symbol: str, ts_utc: int) -> str:
        if symbol == "XAUUSD":
            return is_xauusd_active_session_session_name(ts_utc)
        dt_ny = datetime.fromtimestamp(ts_utc, tz=UTC).astimezone(TZ_NY)
        hm = dt_ny.hour * 60 + dt_ny.minute
        if 9 * 60 + 30 <= hm <= 11 * 60 + 30:
            return "NUEVA_YORK_AM"
        if 11 * 60 + 30 < hm <= 16 * 60:
            return "NUEVA_YORK_PM"
        return "FUERA_RTH"

    def process_closed_bars(
        self,
        *,
        symbol: str,
        m1_bars: list[Bar],
        m5_bars: list[Bar],
        m15_bars: list[Bar],
        h1_bars: list[Bar],
        h4_bars: list[Bar] | None,
        levels: list[LiquidityLevel],
        tick_size: float,
        now_utc: int,
        observed_spread_px: float = 0.0,
        calendar_holidays: set[date] | None = None,
    ) -> tuple[list[SMCEntrySignal], list[SMCTransition], dict[str, Any]]:
        """Ejecuta un paso determinista SMC sobre velas cerradas para `symbol`."""
        smc_cfg = self._smc_cfg()
        atr_p = int(smc_cfg.get("atr_period", 14))
        disp_min = float(smc_cfg.get("displacement_min_atr", 1.0))
        p_left = int(smc_cfg.get("pivot_left", 2))
        p_right = int(smc_cfg.get("pivot_right", 2))
        zone_ttl_h = int(smc_cfg.get("zone_ttl_hours", 24))
        sweep_to_mss = int(smc_cfg.get("reversal_sweep_to_mss_bars", 6))
        mss_to_fvg = int(smc_cfg.get("mss_to_fvg_bars", 3))
        bos_to_fvg = int(smc_cfg.get("bos_to_fvg_bars", 3))
        lim_bars = int(smc_cfg.get("limit_expiry_m5_bars", 12))

        closed_m5 = [b for b in sorted(m5_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
        closed_m15 = [b for b in sorted(m15_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
        closed_h1 = [b for b in sorted(h1_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
        t_htf0 = time.perf_counter_ns()
        closed_h4 = (
            [b for b in sorted(h4_bars, key=lambda x: x.open_time) if b.close_time <= now_utc]
            if h4_bars
            else build_causal_h4_bars(closed_h1, now_utc)
        )
        self.perf_stats["htf_structures_ns"] += time.perf_counter_ns() - t_htf0

        tf_sig = (
            closed_m5[-1].close_time if closed_m5 else 0,
            closed_m15[-1].close_time if closed_m15 else 0,
            closed_h1[-1].close_time if closed_h1 else 0,
            closed_h4[-1].close_time if closed_h4 else 0,
            len(closed_m5),
        )
        prev_last_m5 = self.last_m5_time.get(symbol, 0)
        new_m5_bars = [b for b in closed_m5 if b.open_time > prev_last_m5]
        if prev_last_m5 == 0 and new_m5_bars:
            new_m5_bars = new_m5_bars[-3:]  # Al arranque solo últimas velas recientes sin re-disparar pasado remoto
        if not new_m5_bars and (symbol, "M5") in self.last_structures and tf_sig == self._last_tf_sig.get(symbol):
            return [], [], {
                "h4_ctx": self.last_structures[(symbol, "H4")],
                "h1_ctx": self.last_structures[(symbol, "H1")],
                "m15_ctx": self.last_structures[(symbol, "M15")],
                "m5_ctx": self.last_structures[(symbol, "M5")],
                "dealing_range": self.last_dealing_ranges.get(symbol),
                "liquidity_inventory": classify_liquidity_inventory(levels, now_utc),
                "opening_gaps": list(self._last_opening_gaps.get(symbol, [])),
            }

        t_zn0 = time.perf_counter_ns()
        opening_gaps_dicts = [
            g.to_dict()
            for g in detect_opening_gaps_in_bars(closed_m5, symbol, "M5", now_utc, tick_size=tick_size)[-20:]
        ]
        self.perf_stats["zone_updates_ns"] += time.perf_counter_ns() - t_zn0
        self._last_opening_gaps[symbol] = opening_gaps_dicts
        self._last_tf_sig[symbol] = tf_sig

        signals: list[SMCEntrySignal] = []
        transitions: list[SMCTransition] = []

        if closed_m5:
            self.last_m5_time[symbol] = closed_m5[-1].open_time

        z_map = self.zones_by_sym.setdefault(symbol, {})
        rev_mod = ModalityId.XAUUSD_SMC_REVERSAL.value if symbol == "XAUUSD" else ModalityId.NAS100_SMC_REVERSAL.value
        cont_mod = ModalityId.XAUUSD_SMC_CONTINUATION.value if symbol == "XAUUSD" else ModalityId.NAS100_SMC_CONTINUATION.value
        rev_enabled = bool((self.cfg["modalities"].get(rev_mod) or {}).get("enabled", False))
        cont_enabled = bool((self.cfg["modalities"].get(cont_mod) or {}).get("enabled", False))

        # At startup, establish liquidity state from already closed history
        # before scanning the recent bars; these historical bars emit no setups.
        if prev_last_m5 == 0 and new_m5_bars:
            for historical_bar in closed_m5:
                if historical_bar.open_time >= new_m5_bars[0].open_time:
                    break
                advance_smc_liquidity_after_bar(levels, historical_bar, tick_size)

        if len(closed_m5) < 6 or not new_m5_bars:
            for recent_bar in new_m5_bars:
                advance_smc_liquidity_after_bar(levels, recent_bar, tick_size)
            t_htf1 = time.perf_counter_ns()
            h4_ctx = analyze_smc_structure(closed_h4, "H4", now_utc, left=p_left, right=p_right, atr_period=atr_p, displacement_min_atr=disp_min)
            h1_ctx = analyze_smc_structure(closed_h1, "H1", now_utc, left=p_left, right=p_right, atr_period=atr_p, displacement_min_atr=disp_min)
            m15_ctx = analyze_smc_structure(closed_m15, "M15", now_utc, left=p_left, right=p_right, atr_period=atr_p, displacement_min_atr=disp_min)
            self.perf_stats["htf_structures_ns"] += time.perf_counter_ns() - t_htf1
            m5_ctx = analyze_smc_structure(closed_m5, "M5", now_utc, left=p_left, right=p_right, atr_period=atr_p, displacement_min_atr=disp_min)
            dr = compute_dealing_range(h1_ctx, now_utc) or compute_dealing_range(m15_ctx, now_utc)
            self.last_structures[(symbol, "H4")] = h4_ctx
            self.last_structures[(symbol, "H1")] = h1_ctx
            self.last_structures[(symbol, "M15")] = m15_ctx
            self.last_structures[(symbol, "M5")] = m5_ctx
            self.last_dealing_ranges[symbol] = dr
            t_zn1 = time.perf_counter_ns()
            for f in detect_fvgs_in_bars(closed_m5, symbol, "M5", now_utc, atr_period=atr_p, ttl_hours=zone_ttl_h, tick_size=tick_size)[-80:]:
                if f.zone_id not in z_map:
                    z_map[f.zone_id] = f
            for zid, z in list(z_map.items()):
                update_zone_lifecycle(z, closed_m5, now_utc, tick_size=tick_size)
                if z.status in (ZoneStatus.MITIGATED, ZoneStatus.INVALIDATED, ZoneStatus.EXPIRED) and (now_utc - z.available_from_utc) > 7 * 86400:
                    z_map.pop(zid, None)
            self.perf_stats["zone_updates_ns"] += time.perf_counter_ns() - t_zn1
            return signals, transitions, {
                "h4_ctx": h4_ctx, "h1_ctx": h1_ctx, "m15_ctx": m15_ctx, "m5_ctx": m5_ctx,
                "dealing_range": dr, "liquidity_inventory": classify_liquidity_inventory(levels, now_utc),
                "opening_gaps": opening_gaps_dicts,
            }

        # Caché HTF incremental por corte temporal exacto para no interpretar barras M5 previas con futuros cierres H1/H4/M15
        htf_cache: dict[tuple[int, int, int], tuple[SMCStructureContext, SMCStructureContext, SMCStructureContext, DealingRange | None]] = {}
        m5_ctx = analyze_smc_structure(closed_m5, "M5", now_utc, left=p_left, right=p_right, atr_period=atr_p, displacement_min_atr=disp_min)
        t_zn2 = time.perf_counter_ns()
        det_fvgs_all = detect_fvgs_in_bars(closed_m5, symbol, "M5", now_utc, atr_period=atr_p, ttl_hours=zone_ttl_h, tick_size=tick_size)
        self.perf_stats["zone_updates_ns"] += time.perf_counter_ns() - t_zn2
        m5_atrs = compute_causal_atr(closed_m5, period=atr_p)
        m5_idx_by_open = {b.open_time: i for i, b in enumerate(closed_m5)}
        ev_by_break_bar: dict[int, list[SMCStructureEvent]] = {}
        for ev in m5_ctx.events:
            ev_by_break_bar.setdefault(ev.break_bar_open_utc, []).append(ev)

        h4_ctx = None
        h1_ctx = None
        m15_ctx = None
        dr = None

        # Validar setups SMC cronológicamente barra por barra al instante real de cierre de cada M5 pendiente
        for b5 in new_m5_bars:
            bar_cutoff = int(b5.close_time)
            b5_idx = m5_idx_by_open.get(b5.open_time, -1)
            prev_b5 = closed_m5[b5_idx - 1] if b5_idx > 0 else None
            closed_m5_b = closed_m5[: b5_idx + 1] if b5_idx >= 0 else closed_m5
            bar_events = [e for e in ev_by_break_bar.get(b5.open_time, []) if e.confirmed_at_utc <= bar_cutoff]

            h4_b = [b for b in closed_h4 if b.close_time <= bar_cutoff]
            h1_b = [b for b in closed_h1 if b.close_time <= bar_cutoff]
            m15_b = [b for b in closed_m15 if b.close_time <= bar_cutoff]
            htf_key = (h4_b[-1].close_time if h4_b else 0, h1_b[-1].close_time if h1_b else 0, m15_b[-1].close_time if m15_b else 0)
            cached_htf = htf_cache.get(htf_key)
            if cached_htf is None:
                t_htf2 = time.perf_counter_ns()
                h4_ctx = analyze_smc_structure(h4_b, "H4", bar_cutoff, left=p_left, right=p_right, atr_period=atr_p, displacement_min_atr=disp_min)
                h1_ctx = analyze_smc_structure(h1_b, "H1", bar_cutoff, left=p_left, right=p_right, atr_period=atr_p, displacement_min_atr=disp_min)
                m15_ctx = analyze_smc_structure(m15_b, "M15", bar_cutoff, left=p_left, right=p_right, atr_period=atr_p, displacement_min_atr=disp_min)
                dr = compute_dealing_range(h1_ctx, bar_cutoff) or compute_dealing_range(m15_ctx, bar_cutoff)
                self.perf_stats["htf_structures_ns"] += time.perf_counter_ns() - t_htf2
                htf_cache[htf_key] = (h4_ctx, h1_ctx, m15_ctx, dr)
            else:
                h4_ctx, h1_ctx, m15_ctx, dr = cached_htf

            t_zn3 = time.perf_counter_ns()
            for f in det_fvgs_all:
                if f.available_from_utc <= bar_cutoff and f.zone_id not in z_map:
                    z_map[f.zone_id] = f
            for zid, z in list(z_map.items()):
                update_zone_lifecycle(z, closed_m5_b, bar_cutoff, tick_size=tick_size)
                if z.status in (ZoneStatus.MITIGATED, ZoneStatus.INVALIDATED, ZoneStatus.EXPIRED) and (bar_cutoff - z.available_from_utc) > 7 * 86400:
                    z_map.pop(zid, None)
            self.perf_stats["zone_updates_ns"] += time.perf_counter_ns() - t_zn3

            win_ok, win_reason = check_smc_trading_window(symbol, bar_cutoff, self.cfg, calendar_holidays=calendar_holidays)

            # 1) Avanzar setups activos existentes para `symbol`
            for sid, setup in list(self.active_setups.items()):
                if setup.symbol != symbol:
                    continue
                if setup.state in (
                    SetupState.SETUP_INVALIDATED,
                    SetupState.SETUP_EXPIRED,
                    SetupState.POSITION_CLOSED,
                    SetupState.PENDING_LIMIT_EMITTED,
                ):
                    continue

                # Chequear invalidación del extremo en Reversal mientras espera MSS o FVG
                if setup.sweep_extreme is not None:
                    ext_broken = (
                        setup.direction == Side.BUY and b5.low < setup.sweep_extreme - tick_size + 1e-12
                    ) or (
                        setup.direction == Side.SELL and b5.high > setup.sweep_extreme + tick_size - 1e-12
                    )
                    if ext_broken:
                        setup.invalid_reason = RejectionCode.SETUP_EXTREME_INVALIDATED.value
                        transitions.append(
                            self._transition(
                                setup, SetupState.SETUP_INVALIDATED,
                                f"Setup invalidado: precio rompió extremo del barrido ({setup.sweep_extreme}) antes de completar confirmación.",
                                candles=[b5], rejection_code=RejectionCode.SETUP_EXTREME_INVALIDATED.value,
                            )
                        )
                        continue

                if setup.stage_deadline_utc is not None and b5.close_time > setup.stage_deadline_utc:
                    code = RejectionCode.CONFIRMATION_TIMEOUT.value if setup.state in (SetupState.SWEEP_DETECTED, SetupState.WAITING_MSS) else RejectionCode.NO_VALID_SMC_ZONE.value
                    setup.invalid_reason = code
                    transitions.append(
                        self._transition(
                            setup, SetupState.SETUP_EXPIRED,
                            f"Setup expirado por ventana máxima M5 ({code}).",
                            candles=[b5], rejection_code=code,
                        )
                    )
                    continue

                # A) Reversal esperando MSS real alcista/bajista con Desplazamiento en M5 (no acepta BOS)
                if setup.setup_family == "SMC_REVERSAL_ICT2022" and setup.state in (SetupState.SWEEP_DETECTED, SetupState.WAITING_MSS):
                    match_ev = next(
                        (
                            e for e in bar_events
                            if e.direction == setup.direction.value and e.kind == "MSS" and e.is_displacement
                        ),
                        None,
                    )
                    if match_ev is not None and match_ev.is_displacement:
                        setup.break_event = match_ev
                        setup.displacement_bar = b5
                        setup.displacement_ratio = match_ev.displacement_ratio
                        setup.stage_deadline_utc = b5.close_time + mss_to_fvg * 300
                        transitions.append(
                            self._transition(
                                setup, SetupState.MSS_CONFIRMED,
                                f"MSS {setup.direction.value} M5 confirmado con desplazamiento ATR x{match_ev.displacement_ratio:.2f} sobre {match_ev.broken_swing_price}.",
                                candles=[b5],
                                prices={"broken_swing": match_ev.broken_swing_price, "close": b5.close, "atr_ratio": round(match_ev.displacement_ratio, 2)},
                                decision_data={"break_id": match_ev.event_id, "break_kind": match_ev.kind},
                            )
                        )
                        self._try_bind_reversal_fvg_and_emit(
                            setup=setup, b5=b5, z_map=z_map, tick_size=tick_size,
                            observed_spread_px=observed_spread_px, lim_bars=lim_bars,
                            win_ok=win_ok, win_reason=win_reason, signals=signals, transitions=transitions,
                            now_utc=now_utc,
                        )
                    continue

                # B) Reversal ya con MSS esperando confirmación del primer FVG (máx 3 velas M5)
                if setup.setup_family == "SMC_REVERSAL_ICT2022" and setup.state in (SetupState.MSS_CONFIRMED, SetupState.WAITING_FVG):
                    self._try_bind_reversal_fvg_and_emit(
                        setup=setup, b5=b5, z_map=z_map, tick_size=tick_size,
                        observed_spread_px=observed_spread_px, lim_bars=lim_bars,
                        win_ok=win_ok, win_reason=win_reason, signals=signals, transitions=transitions,
                        now_utc=now_utc,
                    )
                    continue

                # C) Continuation ya con BOS+OB esperando primer FVG asociado (máx 3 velas M5)
                if setup.setup_family == "SMC_CONTINUATION_BOS_OB_FVG" and setup.state == SetupState.WAITING_FVG:
                    self._try_bind_continuation_fvg_and_emit(
                        setup=setup, b5=b5, z_map=z_map, tick_size=tick_size,
                        observed_spread_px=observed_spread_px, lim_bars=lim_bars,
                        win_ok=win_ok, win_reason=win_reason, signals=signals, transitions=transitions,
                        now_utc=now_utc,
                    )
                    continue

            # 2) Detectar NUEVOS setups solo si la ventana horaria del instrumento está habilitada.
            # El mercado consume liquidez también fuera de la ventana de entradas.
            if not win_ok:
                advance_smc_liquidity_after_bar(levels, b5, tick_size)
                continue

            # --- Modelo 1: SMC_REVERSAL_ICT2022 (Barrido liquidez externa en M5) ---
            if rev_enabled and prev_b5 is not None:
                ext_levels = [
                    lv for lv in levels
                    if lv.status in (LevelStatus.AVAILABLE, LevelStatus.TOUCHED, LevelStatus.REACHED)
                    and getattr(lv, "liquidity_scope", "EXTERNAL") == "EXTERNAL"
                    and lv.level_id not in self.consumed_level_ids
                    and lv.available_from_utc <= b5.open_time
                    and (lv.expires_at_utc is None or b5.close_time < lv.expires_at_utc)
                ]
                cat_prio = {"H4_STRUCTURE": 6, "DAILY": 5, "H1_STRUCTURE": 4, "SESSION": 3, "M15_EQUAL_LEVELS": 2}
                ext_levels.sort(key=lambda x: (-cat_prio.get(x.category, 0), x.available_from_utc))
                for lv in ext_levels:
                    ev_sw = evaluate_causal_sweep(lv, b5, prev_b5, tick_size)
                    if not ev_sw.is_cross:
                        continue
                    direction = Side.BUY if lv.direction_side == "LOW" else Side.SELL
                    zlo, zhi = lv.effective_zone()
                    recovered = (b5.close >= zlo - 1e-12) if direction == Side.BUY else (b5.close <= zhi + 1e-12)
                    if not recovered:
                        continue
                    shared_k = f"{rev_mod}:{symbol}:{lv.level_id}:{direction.value}:{b5.open_time}"
                    if shared_k in self.emitted_shared_keys:
                        continue
                    self.consumed_level_ids.add(lv.level_id)
                    lv.status = LevelStatus.SWEPT
                    lv.swept_at_utc = b5.close_time
                    sid = f"SMCREV-{symbol}-{direction.value}-{b5.open_time}-{uuid.uuid4().hex[:6]}"
                    setup = SMCSetup(
                        setup_id=sid,
                        modality=rev_mod,
                        setup_family="SMC_REVERSAL_ICT2022",
                        symbol=symbol,
                        direction=direction,
                        state=SetupState.WAITING_LIQUIDITY_SWEEP,
                        source_level=lv,
                        sweep_bar=b5,
                        sweep_extreme=ev_sw.extreme,
                        reclaim_bar=b5,
                        h4_bias=h4_ctx.bias.value,
                        h1_bias=h1_ctx.bias.value,
                        m15_bias=m15_ctx.bias.value,
                        session_name=self._session_label(symbol, b5.close_time),
                        stage_deadline_utc=b5.close_time + sweep_to_mss * 300,
                        shared_key=shared_k,
                        created_utc=self.clock.iso_now(),
                        updated_utc=self.clock.iso_now(),
                    )
                    transitions.append(
                        self._transition(
                            setup, SetupState.SWEEP_DETECTED,
                            f"Barrido externo M5 y recuperación en vela cerrada de {lv.level_type} ({lv.price}), extremo {ev_sw.extreme}. Esperando MSS M5 (máx {sweep_to_mss} velas).",
                            candles=[b5],
                            prices={"level": lv.price, "sweep_extreme": ev_sw.extreme},
                            decision_data={"level_id": lv.level_id, "level_type": lv.level_type, "category": lv.category},
                        )
                    )
                    self.active_setups[sid] = setup
                    break  # Máximo 1 barrido por barra M5 para evitar cascada simultánea

            # Never let another scanner consume the current sweep before Reversal
            # sees it. After evaluating it, spend all observed liquidity before
            # selecting targets for any signal from this candle.
            advance_smc_liquidity_after_bar(levels, b5, tick_size)

            # --- Modelo 2: SMC_CONTINUATION_BOS_OB_FVG (Contexto H1 + BOS M5 c/ desplazamiento + OB obligatorio) ---
            if cont_enabled and h1_ctx.bias in (StructureBias.BULLISH, StructureBias.BEARISH):
                req_dir = "BUY" if h1_ctx.bias == StructureBias.BULLISH else "SELL"
                bos_ev = next(
                    (
                        e for e in bar_events
                        if e.kind == "BOS" and e.direction == req_dir and e.is_displacement and e.event_id not in self.consumed_break_ids
                    ),
                    None,
                )
                if bos_ev is not None:
                    self.consumed_break_ids.add(bos_ev.event_id)
                    direction = Side.BUY if req_dir == "BUY" else Side.SELL
                    ob = detect_order_block_for_break(
                        closed_m5_b,
                        b5.open_time,
                        req_dir,
                        symbol,
                        "M5",
                        bos_ev.event_id,
                        bos_ev.displacement_ratio,
                        available_from_utc=b5.close_time,
                        ttl_hours=zone_ttl_h,
                    )
                    # En SMC Continuation BOS+OB+FVG el Order Block válido es obligatorio
                    if ob is None:
                        sid_rej = f"SMCCONT-{symbol}-{req_dir}-{b5.open_time}-{uuid.uuid4().hex[:6]}"
                        rej_setup = SMCSetup(
                            setup_id=sid_rej,
                            modality=cont_mod,
                            setup_family="SMC_CONTINUATION_BOS_OB_FVG",
                            symbol=symbol,
                            direction=direction,
                            state=SetupState.SCANNING,
                            break_event=bos_ev,
                            displacement_bar=b5,
                            displacement_ratio=bos_ev.displacement_ratio,
                            h4_bias=h4_ctx.bias.value,
                            h1_bias=h1_ctx.bias.value,
                            m15_bias=m15_ctx.bias.value,
                            session_name=self._session_label(symbol, b5.close_time),
                            invalid_reason=RejectionCode.NO_VALID_SMC_ZONE.value,
                            created_utc=self.clock.iso_now(),
                            updated_utc=self.clock.iso_now(),
                        )
                        transitions.append(
                            self._transition(
                                rej_setup,
                                SetupState.SETUP_INVALIDATED,
                                f"BOS {req_dir} en M5 descartado en Continuation: sin Order Block válido previo al desplazamiento.",
                                candles=[b5],
                                decision_data={"break_id": bos_ev.event_id},
                                rejection_code=RejectionCode.NO_VALID_SMC_ZONE.value,
                            )
                        )
                        self.active_setups[sid_rej] = rej_setup
                        continue

                    z_map[ob.zone_id] = ob
                    inv_sw_px: float | None = None
                    if direction == Side.BUY:
                        cand_sws = [s.pivot.price for s in m5_ctx.swing_lows if s.pivot.confirmed_at_utc <= b5.open_time]
                        if cand_sws:
                            inv_sw_px = cand_sws[-1]
                    else:
                        cand_sws = [s.pivot.price for s in m5_ctx.swing_highs if s.pivot.confirmed_at_utc <= b5.open_time]
                        if cand_sws:
                            inv_sw_px = cand_sws[-1]

                    raw_inv_extreme = (min(ob.wick_low, inv_sw_px) if direction == Side.BUY else max(ob.wick_high, inv_sw_px)) if inv_sw_px is not None else (ob.wick_low if direction == Side.BUY else ob.wick_high)
                    basis_str = "OB completo + swing invalidador del impulso" if inv_sw_px is not None else "Extremo completo del Order Block asociado"

                    shared_k = f"{cont_mod}:{symbol}:{bos_ev.event_id}"
                    if raw_inv_extreme is not None and shared_k not in self.emitted_shared_keys:
                        sid = f"SMCCONT-{symbol}-{req_dir}-{b5.open_time}-{uuid.uuid4().hex[:6]}"
                        setup = SMCSetup(
                            setup_id=sid,
                            modality=cont_mod,
                            setup_family="SMC_CONTINUATION_BOS_OB_FVG",
                            symbol=symbol,
                            direction=direction,
                            state=SetupState.SCANNING,
                            break_event=bos_ev,
                            displacement_bar=b5,
                            displacement_ratio=bos_ev.displacement_ratio,
                            ob=ob,
                            sweep_extreme=raw_inv_extreme,
                            dealing_range=dr,
                            h4_bias=h4_ctx.bias.value,
                            h1_bias=h1_ctx.bias.value,
                            m15_bias=m15_ctx.bias.value,
                            session_name=self._session_label(symbol, b5.close_time),
                            stage_deadline_utc=b5.close_time + bos_to_fvg * 300,
                            shared_key=shared_k,
                            created_utc=self.clock.iso_now(),
                            updated_utc=self.clock.iso_now(),
                        )
                        setup.sl_audit["invalidation_basis"] = basis_str
                        setup.sl_audit["impulse_swing_inv"] = inv_sw_px
                        transitions.append(
                            self._transition(
                                setup, SetupState.WAITING_FVG,
                                f"BOS {req_dir} en M5 (H1 {h1_ctx.bias.value}) con desplazamiento ATR x{bos_ev.displacement_ratio:.2f} y OB cuerpo [{ob.zone_low}, {ob.zone_high}]. Buscando primer FVG asociado (máx {bos_to_fvg} velas).",
                                candles=[b5],
                                prices={"broken_swing": bos_ev.broken_swing_price, "ob_low": ob.zone_low, "ob_high": ob.zone_high},
                                decision_data={"break_id": bos_ev.event_id, "ob_id": ob.zone_id},
                            )
                        )
                        self.active_setups[sid] = setup
                        self._try_bind_continuation_fvg_and_emit(
                            setup=setup, b5=b5, z_map=z_map, tick_size=tick_size,
                            observed_spread_px=observed_spread_px, lim_bars=lim_bars,
                            win_ok=win_ok, win_reason=win_reason, signals=signals, transitions=transitions,
                            now_utc=now_utc,
                        )

        assert h4_ctx is not None and h1_ctx is not None and m15_ctx is not None
        self.last_structures[(symbol, "H4")] = h4_ctx
        self.last_structures[(symbol, "H1")] = h1_ctx
        self.last_structures[(symbol, "M15")] = m15_ctx
        self.last_structures[(symbol, "M5")] = m5_ctx
        self.last_dealing_ranges[symbol] = dr

        return signals, transitions, {
            "h4_ctx": h4_ctx,
            "h1_ctx": h1_ctx,
            "m15_ctx": m15_ctx,
            "m5_ctx": m5_ctx,
            "dealing_range": dr,
            "liquidity_inventory": classify_liquidity_inventory(levels, now_utc),
            "opening_gaps": opening_gaps_dicts,
        }

    def _find_first_associated_fvg(
        self,
        setup: SMCSetup,
        b5: Bar,
        z_map: dict[str, FairValueGap | OrderBlock],
    ) -> FairValueGap | None:
        assert setup.break_event is not None
        be = setup.break_event
        disp_min = float(self._smc_cfg().get("displacement_min_atr", 1.0))
        candidates = [
            z for z in z_map.values()
            if isinstance(z, FairValueGap)
            and z.symbol == setup.symbol
            and z.timeframe == "M5"
            and z.direction == setup.direction.value
            and z.available_from_utc >= be.break_bar_open_utc
            and z.available_from_utc <= b5.close_time
            and z.status in (ZoneStatus.AVAILABLE, ZoneStatus.PARTIALLY_MITIGATED)
            and be.break_bar_open_utc in (z.bar1_open_utc, z.bar2_open_utc, z.bar3_open_utc)
            and (z.displacement_ratio + 1e-12 >= disp_min or be.displacement_ratio + 1e-12 >= disp_min)
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda z: z.available_from_utc)
        return candidates[0]

    def _try_bind_reversal_fvg_and_emit(
        self,
        *,
        setup: SMCSetup,
        b5: Bar,
        z_map: dict[str, FairValueGap | OrderBlock],
        tick_size: float,
        observed_spread_px: float,
        lim_bars: int,
        win_ok: bool,
        win_reason: str,
        signals: list[SMCEntrySignal],
        transitions: list[SMCTransition],
        now_utc: int,
    ) -> None:
        fvg = self._find_first_associated_fvg(setup, b5, z_map)
        if fvg is None:
            if setup.state == SetupState.MSS_CONFIRMED:
                transitions.append(
                    self._transition(
                        setup, SetupState.WAITING_FVG,
                        "MSS confirmado; esperando cierre del primer FVG asociado causalmente al desplazamiento.",
                        candles=[b5],
                    )
                )
            return

        if not win_ok:
            setup.invalid_reason = RejectionCode.OUTSIDE_TRADING_WINDOW.value
            transitions.append(
                self._transition(setup, SetupState.SETUP_INVALIDATED, f"Setup descartado: {win_reason}", candles=[b5], rejection_code=RejectionCode.OUTSIDE_TRADING_WINDOW.value)
            )
            return

        expiry_utc = b5.close_time + lim_bars * 300
        if expiry_utc <= now_utc:
            setup.invalid_reason = RejectionCode.PENDING_ORDER_EXPIRED.value
            transitions.append(
                self._transition(setup, SetupState.SETUP_EXPIRED, "Setup Reversal descartado por retraso/reinicio: vigencia M5 ya vencida antes de emitir orden.", candles=[b5], rejection_code=RejectionCode.PENDING_ORDER_EXPIRED.value)
            )
            return

        be_id = setup.break_event.event_id if setup.break_event else ""
        fvg.associated_break_id = be_id
        setup.fvg = fvg
        ratio = float(self._smc_cfg().get("fvg_entry_ratio", 0.5))
        raw_entry = fvg.zone_low + ratio * (fvg.zone_high - fvg.zone_low)
        entry_px = _snap_price(raw_entry, tick_size, up=(setup.direction == Side.SELL))
        setup.entry_limit_price = entry_px
        setup.zone_selection_reason = "FVG_50_MIDPOINT"
        assert setup.sweep_extreme is not None
        sl_px, sl_audit = self._compute_sl(setup.direction, setup.sweep_extreme, tick_size, observed_spread_px, "SL detrás del extremo del barrido")
        sl_audit["associated_break_id"] = be_id
        sl_audit["fvg_bars"] = [fvg.bar1_open_utc, fvg.bar2_open_utc, fvg.bar3_open_utc]
        setup.sl_price = sl_px
        setup.sl_audit = sl_audit
        setup.limit_expiry_utc = expiry_utc
        self.emitted_shared_keys.add(setup.shared_key)

        dr_ctx = setup.dealing_range.classify_price(entry_px, setup.direction.value) if setup.dealing_range else {}
        transitions.append(
            self._transition(
                setup, SetupState.FVG_OB_READY,
                f"Primer FVG {setup.direction.value} M5 [{fvg.zone_low}, {fvg.zone_high}] disponible. Entrada Limit 50% en {entry_px}, SL {sl_px}.",
                candles=[b5],
                prices={"fvg_low": fvg.zone_low, "fvg_high": fvg.zone_high, "entry_limit": entry_px, "sl": sl_px},
                decision_data={"fvg_id": fvg.zone_id, "associated_break_id": be_id, "fvg_bars": [fvg.bar1_open_utc, fvg.bar2_open_utc, fvg.bar3_open_utc], "dealing_range_ctx": dr_ctx},
            )
        )
        transitions.append(
            self._transition(
                setup, SetupState.VALIDATING_TRADE,
                f"Validando liquidez objetivo externa y RR >= 2.0R para orden {setup.direction.value} LIMIT @ {entry_px}.",
                candles=[b5],
            )
        )
        sig_reason = (
            f"SMC Reversal ({setup.source_level.level_type if setup.source_level else ''}) -> "
            f"MSS M5 ATR x{setup.displacement_ratio:.2f} -> FVG 50% @ {entry_px}"
        )
        signals.append(
            SMCEntrySignal(
                setup=setup,
                modality=setup.modality,
                setup_family=setup.setup_family,
                symbol=setup.symbol,
                direction=setup.direction,
                entry_limit_price=entry_px,
                sl_price=sl_px,
                sl_audit=sl_audit,
                expiry_utc=setup.limit_expiry_utc,
                h4_bias=setup.h4_bias,
                h1_bias=setup.h1_bias,
                m15_bias=setup.m15_bias,
                session_name=setup.session_name,
                human_reason=sig_reason,
            )
        )

    def _try_bind_continuation_fvg_and_emit(
        self,
        *,
        setup: SMCSetup,
        b5: Bar,
        z_map: dict[str, FairValueGap | OrderBlock],
        tick_size: float,
        observed_spread_px: float,
        lim_bars: int,
        win_ok: bool,
        win_reason: str,
        signals: list[SMCEntrySignal],
        transitions: list[SMCTransition],
        now_utc: int,
    ) -> None:
        ob = setup.ob
        if ob is None or ob.status not in (ZoneStatus.AVAILABLE, ZoneStatus.PARTIALLY_MITIGATED):
            setup.invalid_reason = RejectionCode.NO_VALID_SMC_ZONE.value
            transitions.append(
                self._transition(setup, SetupState.SETUP_INVALIDATED, "Setup Continuation descartado: Order Block ya mitigado/invalidado antes del FVG.", candles=[b5], rejection_code=RejectionCode.NO_VALID_SMC_ZONE.value)
            )
            return

        fvg = self._find_first_associated_fvg(setup, b5, z_map)
        if fvg is None:
            return
        if not win_ok:
            setup.invalid_reason = RejectionCode.OUTSIDE_TRADING_WINDOW.value
            transitions.append(
                self._transition(setup, SetupState.SETUP_INVALIDATED, f"Setup descartado: {win_reason}", candles=[b5], rejection_code=RejectionCode.OUTSIDE_TRADING_WINDOW.value)
            )
            return

        expiry_utc = b5.close_time + lim_bars * 300
        if expiry_utc <= now_utc:
            setup.invalid_reason = RejectionCode.PENDING_ORDER_EXPIRED.value
            transitions.append(
                self._transition(setup, SetupState.SETUP_EXPIRED, "Setup Continuation descartado por retraso/reinicio: vigencia M5 ya vencida antes de emitir orden.", candles=[b5], rejection_code=RejectionCode.PENDING_ORDER_EXPIRED.value)
            )
            return

        be_id = setup.break_event.event_id if setup.break_event else ""
        fvg.associated_break_id = be_id
        setup.fvg = fvg
        ov_lo = max(ob.zone_low, fvg.zone_low)
        ov_hi = min(ob.zone_high, fvg.zone_high)
        if ov_lo < ov_hi - 1e-12:
            raw_entry = 0.5 * (ov_lo + ov_hi)
            sel_reason = f"Intersección OB∩FVG [{round(ov_lo, 4)}, {round(ov_hi, 4)}]"
        else:
            raw_entry = fvg.midpoint
            sel_reason = "Primer FVG asociado al 50% (con OB válido presente, sin intersección)"

        entry_px = _snap_price(raw_entry, tick_size, up=(setup.direction == Side.SELL))
        setup.entry_limit_price = entry_px
        setup.zone_selection_reason = sel_reason
        assert setup.sweep_extreme is not None
        sl_basis = str(setup.sl_audit.get("invalidation_basis") or "SL invalidador impulso BOS/OB")
        sl_px, sl_audit = self._compute_sl(setup.direction, setup.sweep_extreme, tick_size, observed_spread_px, sl_basis)
        sl_audit["impulse_swing_inv"] = setup.sl_audit.get("impulse_swing_inv")
        sl_audit["associated_break_id"] = be_id
        sl_audit["fvg_bars"] = [fvg.bar1_open_utc, fvg.bar2_open_utc, fvg.bar3_open_utc]
        setup.sl_price = sl_px
        setup.sl_audit = sl_audit
        setup.limit_expiry_utc = expiry_utc
        self.emitted_shared_keys.add(setup.shared_key)

        dr_ctx = setup.dealing_range.classify_price(entry_px, setup.direction.value) if setup.dealing_range else {}
        transitions.append(
            self._transition(
                setup, SetupState.FVG_OB_READY,
                f"{sel_reason}. Entrada Limit en {entry_px}, SL {sl_px}.",
                candles=[b5],
                prices={"fvg_low": fvg.zone_low, "fvg_high": fvg.zone_high, "ob_low": ob.zone_low, "ob_high": ob.zone_high, "entry_limit": entry_px, "sl": sl_px},
                decision_data={"fvg_id": fvg.zone_id, "ob_id": ob.zone_id, "associated_break_id": be_id, "fvg_bars": [fvg.bar1_open_utc, fvg.bar2_open_utc, fvg.bar3_open_utc], "dealing_range_ctx": dr_ctx},
            )
        )
        transitions.append(
            self._transition(
                setup, SetupState.VALIDATING_TRADE,
                f"Validando liquidez objetivo externa y RR >= 2.0R para orden {setup.direction.value} LIMIT @ {entry_px}.",
                candles=[b5],
            )
        )
        sig_reason = (
            f"SMC Continuation (H1 {setup.h1_bias}) -> BOS M5 ATR x{setup.displacement_ratio:.2f} -> {sel_reason} @ {entry_px}"
        )
        signals.append(
            SMCEntrySignal(
                setup=setup,
                modality=setup.modality,
                setup_family=setup.setup_family,
                symbol=setup.symbol,
                direction=setup.direction,
                entry_limit_price=entry_px,
                sl_price=sl_px,
                sl_audit=sl_audit,
                expiry_utc=setup.limit_expiry_utc,
                h4_bias=setup.h4_bias,
                h1_bias=setup.h1_bias,
                m15_bias=setup.m15_bias,
                session_name=setup.session_name,
                human_reason=sig_reason,
            )
        )
