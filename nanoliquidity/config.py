"""Carga, validación estricta y persistencia atómica de la configuración de NanoLiquidity."""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import ModalityId, OperationalMode
from .time_utils import UTC

EXPECTED_MAGICS: dict[str, int] = {
    ModalityId.GOLD_LIQUIDITY_TREND.value: 26120101,
    ModalityId.GOLD_LIQUIDITY_FREE.value: 26120102,
    ModalityId.NASDAQ_OPENING_RANGE.value: 26120103,
    ModalityId.XAUUSD_SMC_REVERSAL.value: 26130101,
    ModalityId.XAUUSD_SMC_CONTINUATION.value: 26130102,
    ModalityId.NAS100_SMC_REVERSAL.value: 26130103,
    ModalityId.NAS100_SMC_CONTINUATION.value: 26130104,
}

V12_REQUIRED_MODALITIES: set[str] = {
    ModalityId.GOLD_LIQUIDITY_TREND.value,
    ModalityId.GOLD_LIQUIDITY_FREE.value,
    ModalityId.NASDAQ_OPENING_RANGE.value,
}

EXPECTED_SYMBOLS: dict[str, str] = {
    ModalityId.GOLD_LIQUIDITY_TREND.value: "XAUUSD",
    ModalityId.GOLD_LIQUIDITY_FREE.value: "XAUUSD",
    ModalityId.NASDAQ_OPENING_RANGE.value: "NAS100",
    ModalityId.XAUUSD_SMC_REVERSAL.value: "XAUUSD",
    ModalityId.XAUUSD_SMC_CONTINUATION.value: "XAUUSD",
    ModalityId.NAS100_SMC_REVERSAL.value: "NAS100",
    ModalityId.NAS100_SMC_CONTINUATION.value: "NAS100",
}


class ConfigError(ValueError):
    """Error de validación de configuración."""


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def validate_config(cfg: dict[str, Any]) -> None:
    """Valida invariantes estratégicas, de riesgo, seguridad y formato."""
    if not isinstance(cfg, dict):
        raise ConfigError("La configuración debe ser un objeto JSON.")

    mode = cfg.get("operational_mode")
    if mode not in {m.value for m in OperationalMode}:
        raise ConfigError(f"operational_mode inválido: {mode}")

    if "pepperstone" not in str(cfg.get("broker", "")).lower():
        raise ConfigError("El broker configurado debe ser Pepperstone.")
    if cfg.get("account_type_required") != "DEMO":
        raise ConfigError("Solo se permite operar en cuentas DEMO en V1.0.")
    if cfg.get("currency_required") != "USD":
        raise ConfigError("La moneda requerida debe ser USD.")
    if cfg.get("margin_mode_required") != 2:
        raise ConfigError("Se requiere cuenta Hedge (margin_mode_required=2).")

    dash = cfg.get("dashboard") or {}
    host = dash.get("host")
    port = dash.get("port")
    if host not in ("127.0.0.1", "localhost"):
        raise ConfigError("El dashboard debe escuchar únicamente en localhost/127.0.0.1 por defecto.")
    if type(port) is not int or not (1024 <= port <= 65535):
        raise ConfigError("Puerto de dashboard inválido.")

    symbols = cfg.get("symbols") or {}
    if set(symbols.keys()) != {"XAUUSD", "NAS100"}:
        raise ConfigError("Los instrumentos autorizados son exclusivamente XAUUSD y NAS100.")

    modalities = cfg.get("modalities") or {}
    mod_keys = set(modalities.keys())
    if not V12_REQUIRED_MODALITIES.issubset(mod_keys) or not mod_keys.issubset(set(EXPECTED_MAGICS.keys())):
        raise ConfigError("Modalidades requeridas: GOLD_LIQUIDITY_TREND, GOLD_LIQUIDITY_FREE, NASDAQ_OPENING_RANGE (más SMC opcionales V1.3).")
    seen_magics: set[int] = set()
    for mod_name, mod_cfg in modalities.items():
        if not isinstance(mod_cfg.get("enabled"), bool):
            raise ConfigError(f"{mod_name}.enabled debe ser booleano.")
        magic = mod_cfg.get("magic")
        if magic != EXPECTED_MAGICS[mod_name] or magic in seen_magics:
            raise ConfigError(f"Magic Number inválido o duplicado en {mod_name}: {magic}")
        seen_magics.add(magic)
        if mod_cfg.get("symbol") != EXPECTED_SYMBOLS[mod_name]:
            raise ConfigError(f"Símbolo inválido para {mod_name}.")
        if mod_cfg.get("max_positions") != 1:
            raise ConfigError(f"{mod_name}.max_positions debe ser 1 según la gestión de riesgo.")

    risk = cfg.get("risk") or {}
    for key in (
        "max_risk_per_trade_usd",
        "daily_loss_budget_usd",
        "max_simultaneous_exposure_usd",
        "min_net_rr",
        "daily_target_usd",
        "min_equity_usd",
    ):
        if not _is_finite_number(risk.get(key)) or risk[key] <= 0:
            raise ConfigError(f"Parámetro de riesgo inválido: risk.{key}")

    if risk["min_net_rr"] < 4.0:
        raise ConfigError("El RR neto mínimo obligatorio es 4.0.")
    if "fixed_target_rr" in risk and (not _is_finite_number(risk["fixed_target_rr"]) or risk["fixed_target_rr"] < 4.0):
        raise ConfigError("El objetivo TP fijo estratégico debe ser >= 4.0R neto.")
    if risk["max_risk_per_trade_usd"] > risk["max_simultaneous_exposure_usd"]:
        raise ConfigError("El riesgo por operación no puede superar la exposición simultánea máxima.")
    if risk["max_simultaneous_exposure_usd"] > risk["daily_loss_budget_usd"]:
        raise ConfigError("La exposición simultánea no puede superar el presupuesto diario.")
    if risk.get("max_positions_total") != 3 or risk.get("max_positions_per_modality") != 1:
        raise ConfigError("Límites de posiciones simultáneas obligatorios: 3 totales, 1 por modalidad.")
    if risk.get("break_even_enabled") or risk.get("trailing_stop_enabled") or risk.get("partial_close_enabled"):
        raise ConfigError("Break-even automático, trailing stop y cierres parciales deben permanecer desactivados.")

    exe = cfg.get("execution") or {}
    comm = exe.get("commission_round_trip_per_lot")
    if not isinstance(comm, dict) or set(comm.keys()) != {"XAUUSD", "NAS100"}:
        raise ConfigError("Debe configurar commission_round_trip_per_lot para XAUUSD y NAS100.")
    for sym, val in comm.items():
        if not _is_finite_number(val) or val < 0:
            raise ConfigError(f"Comisión inválida para {sym}.")

    slip = exe.get("slippage_buffer_ticks") or {}
    spread_ticks = exe.get("max_spread_ticks") or {}
    for sym in ("XAUUSD", "NAS100"):
        if type(slip.get(sym)) is not int or slip[sym] < 0:
            raise ConfigError(f"slippage_buffer_ticks inválido para {sym}.")
        if type(spread_ticks.get(sym)) is not int or spread_ticks[sym] <= 0:
            raise ConfigError(f"max_spread_ticks inválido para {sym}.")

    if not _is_finite_number(exe.get("max_spread_fraction_of_sl")) or not (0 < exe["max_spread_fraction_of_sl"] <= 0.5):
        raise ConfigError("max_spread_fraction_of_sl debe estar en (0, 0.5].")
    if not _is_finite_number(exe.get("max_quote_age_seconds")) or exe["max_quote_age_seconds"] <= 0:
        raise ConfigError("max_quote_age_seconds inválido.")
    if type(exe.get("retest_tolerance_ticks")) is not int or exe["retest_tolerance_ticks"] < 0 or exe["retest_tolerance_ticks"] > 5:
        raise ConfigError("retest_tolerance_ticks debe ser entero entre 0 y 5.")
    if type(exe.get("sl_buffer_ticks")) is not int or exe["sl_buffer_ticks"] < 0:
        raise ConfigError("sl_buffer_ticks debe ser entero >= 0.")
    if type(exe.get("tp_margin_ticks")) is not int or exe["tp_margin_ticks"] < 0:
        raise ConfigError("tp_margin_ticks debe ser entero >= 0.")
    if type(exe.get("predictable_swap_days")) is not int or exe["predictable_swap_days"] < 0:
        raise ConfigError("predictable_swap_days debe ser entero >= 0.")

    sl = cfg.get("strategy_liquidity") or {}
    if sl.get("reclaim_max_m1_bars", 3) != 3 or sl.get("confirmation_max_m1_bars", 3) != 3:
        raise ConfigError("Las ventanas de confirmación M1 de Motor A (3 velas M1 recuperación / confirmación) deben ser 3.")
    wick_min = sl.get("rejection_min_wick_ratio", 0.50)
    if not _is_finite_number(wick_min) or not (0.0 < wick_min < 1.0):
        raise ConfigError("rejection_min_wick_ratio debe estar en (0, 1).")
    if type(sl.get("m15_level_ttl_hours", 24)) is not int or sl.get("m15_level_ttl_hours", 24) < 1:
        raise ConfigError("m15_level_ttl_hours debe ser entero >= 1.")
    if (
        sl.get("h1_pivot_left") != 2
        or sl.get("h1_pivot_right") != 2
        or sl.get("m15_pivot_left", 2) != 2
        or sl.get("m15_pivot_right", 2) != 2
        or sl.get("m5_pivot_left") != 2
        or sl.get("m5_pivot_right") != 2
    ):
        raise ConfigError("Los pivotes estructurales requieren exactamente 2 velas a izquierda y 2 a derecha.")

    orb = cfg.get("strategy_orb") or {}
    if orb.get("or_start_ny") != "09:30" or orb.get("or_end_ny") != "09:45" or orb.get("entry_end_ny") != "16:00":
        raise ConfigError("Horarios de ORB obligatorios en V1.2: 09:30-09:45 apertura, 16:00 fin ventana NY (adaptado a cierre anticipado).")

    smc = cfg.get("strategy_smc")
    if smc is not None:
        if not _is_finite_number(smc.get("min_net_rr")) or float(smc["min_net_rr"]) < 2.0:
            raise ConfigError("El RR neto mínimo estratégico para SMC es 2.0.")
        if type(smc.get("atr_period", 14)) is not int or int(smc.get("atr_period", 14)) < 5:
            raise ConfigError("strategy_smc.atr_period inválido.")
        if not _is_finite_number(smc.get("displacement_min_atr", 1.0)) or float(smc.get("displacement_min_atr", 1.0)) <= 0:
            raise ConfigError("strategy_smc.displacement_min_atr debe ser > 0.")
        if type(smc.get("limit_expiry_m5_bars", 12)) is not int or int(smc.get("limit_expiry_m5_bars", 12)) < 1:
            raise ConfigError("strategy_smc.limit_expiry_m5_bars debe ser entero >= 1.")

    news = cfg.get("news") or {}
    if type(news.get("block_before_minutes")) is not int or news["block_before_minutes"] < 15:
        raise ConfigError("El bloqueo previo a noticias debe ser al menos 15 minutos.")
    if type(news.get("block_after_minutes")) is not int or news["block_after_minutes"] < 15:
        raise ConfigError("El bloqueo posterior a noticias debe ser al menos 15 minutos.")
    if "USD" not in (news.get("currencies") or []):
        raise ConfigError("El calendario económico debe filtrar divisas USD.")

    wc = cfg.get("weekly_close") or {}
    if type(wc.get("block_entries_before_minutes")) is not int or wc["block_entries_before_minutes"] < 1:
        raise ConfigError("block_entries_before_minutes inválido.")
    if type(wc.get("force_close_before_minutes")) is not int or wc["force_close_before_minutes"] < 1:
        raise ConfigError("force_close_before_minutes inválido.")
    if wc["block_entries_before_minutes"] < wc["force_close_before_minutes"]:
        raise ConfigError("El bloqueo de nuevas entradas debe iniciar antes o junto con el cierre semanal obligatorio.")


def load_config(path: str | Path) -> dict[str, Any]:
    """Lee y valida la configuración desde disco."""
    p = Path(path)
    cfg = json.loads(p.read_text(encoding="utf-8-sig"))
    validate_config(cfg)
    return cfg


def save_config_atomic(path: str | Path, new_cfg: dict[str, Any]) -> dict[str, Any]:
    """Valida y persiste la configuración de manera atómica."""
    p = Path(path)
    candidate = copy.deepcopy(new_cfg)
    validate_config(candidate)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(p.parent), prefix=".cfg.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(candidate, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, p)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
    return candidate


def apply_config_patch(current_cfg: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Aplica cambios permitidos desde el dashboard sin permitir desactivar controles de seguridad críticos."""
    updated = copy.deepcopy(current_cfg)

    if "modalities" in patch and isinstance(patch["modalities"], dict):
        for mod_id, mod_patch in patch["modalities"].items():
            if mod_id not in updated["modalities"]:
                raise ConfigError(f"Modalidad desconocida: {mod_id}")
            if "enabled" in mod_patch:
                updated["modalities"][mod_id]["enabled"] = bool(mod_patch["enabled"])

    if "risk" in patch and isinstance(patch["risk"], dict):
        for k in (
            "max_risk_per_trade_usd",
            "daily_loss_budget_usd",
            "max_simultaneous_exposure_usd",
            "daily_target_usd",
            "min_equity_usd",
            "min_net_rr",
        ):
            if k in patch["risk"]:
                updated["risk"][k] = float(patch["risk"][k])

    if "execution" in patch and isinstance(patch["execution"], dict):
        for k in ("max_spread_fraction_of_sl", "max_quote_age_seconds"):
            if k in patch["execution"]:
                updated["execution"][k] = float(patch["execution"][k])
        for k in ("retest_tolerance_ticks", "sl_buffer_ticks", "tp_margin_ticks", "predictable_swap_days"):
            if k in patch["execution"]:
                updated["execution"][k] = int(patch["execution"][k])
        for k in ("commission_round_trip_per_lot", "slippage_buffer_ticks", "max_spread_ticks"):
            if k in patch["execution"] and isinstance(patch["execution"][k], dict):
                for sym, val in patch["execution"][k].items():
                    if sym in updated["execution"][k]:
                        updated["execution"][k][sym] = int(val) if "ticks" in k else float(val)

    if "news" in patch and isinstance(patch["news"], dict):
        for k in ("block_before_minutes", "block_after_minutes", "refresh_interval_minutes", "max_cache_age_minutes"):
            if k in patch["news"]:
                updated["news"][k] = int(patch["news"][k])

    if "weekly_close" in patch and isinstance(patch["weekly_close"], dict):
        for k in ("block_entries_before_minutes", "force_close_before_minutes"):
            if k in patch["weekly_close"]:
                updated["weekly_close"][k] = int(patch["weekly_close"][k])

    validate_config(updated)
    return updated


def config_public_view(cfg: dict[str, Any]) -> dict[str, Any]:
    """Devuelve configuración sin datos sensibles (en NanoLiquidity no se almacenan secretos en config.json)."""
    return copy.deepcopy(cfg)


def utc_iso_now() -> str:
    return datetime.now(tz=UTC).isoformat()
