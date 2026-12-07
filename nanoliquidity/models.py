"""Modelos de dominio, enumeraciones y estructuras inmutables de NanoLiquidity."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class OperationalMode(str, Enum):
    MONITOR_ONLY = "MONITOR_ONLY"
    DEMO_ORDERS = "DEMO_ORDERS"
    PAUSED = "PAUSED"
    BACKTEST = "BACKTEST"


ENGINE_VERSION = "1.3.2"


class ModalityId(str, Enum):
    GOLD_LIQUIDITY_TREND = "GOLD_LIQUIDITY_TREND"
    GOLD_LIQUIDITY_FREE = "GOLD_LIQUIDITY_FREE"
    NASDAQ_OPENING_RANGE = "NASDAQ_OPENING_RANGE"
    XAUUSD_SMC_REVERSAL = "XAUUSD_SMC_REVERSAL"
    XAUUSD_SMC_CONTINUATION = "XAUUSD_SMC_CONTINUATION"
    NAS100_SMC_REVERSAL = "NAS100_SMC_REVERSAL"
    NAS100_SMC_CONTINUATION = "NAS100_SMC_CONTINUATION"


SMC_MODALITIES: tuple[str, ...] = (
    ModalityId.XAUUSD_SMC_REVERSAL.value,
    ModalityId.XAUUSD_SMC_CONTINUATION.value,
    ModalityId.NAS100_SMC_REVERSAL.value,
    ModalityId.NAS100_SMC_CONTINUATION.value,
)


class ZoneStatus(str, Enum):
    FORMING = "FORMING"
    AVAILABLE = "AVAILABLE"
    PARTIALLY_MITIGATED = "PARTIALLY_MITIGATED"
    MITIGATED = "MITIGATED"
    INVALIDATED = "INVALIDATED"
    EXPIRED = "EXPIRED"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class StructureBias(str, Enum):
    BULLISH = "ALCISTA"
    BEARISH = "BAJISTA"
    SIDEWAYS = "LATERAL"
    INDETERMINATE = "INDETERMINADA"


class LevelStatus(str, Enum):
    FORMING = "FORMING"
    AVAILABLE = "AVAILABLE"
    TOUCHED = "TOUCHED"
    REACHED = "REACHED"
    SWEPT = "SWEPT"
    CONSUMED = "CONSUMED"
    INVALIDATED = "INVALIDATED"
    EXPIRED = "EXPIRED"


class RejectionCode(str, Enum):
    INVALID_LIQUIDITY_LEVEL = "INVALID_LIQUIDITY_LEVEL"
    LEVEL_EXPIRED = "LEVEL_EXPIRED"
    LEVEL_ALREADY_CONSUMED = "LEVEL_ALREADY_CONSUMED"
    ALREADY_CONSUMED = "LEVEL_ALREADY_CONSUMED"
    LEVEL_NOT_CONFIRMED = "LEVEL_NOT_CONFIRMED"
    CROSS_NOT_CONFIRMED = "CROSS_NOT_CONFIRMED"
    SWEEP_NOT_CONFIRMED = "SWEEP_NOT_CONFIRMED"
    RECLAIM_TIMEOUT = "RECLAIM_TIMEOUT"
    REJECTION_WICK_TOO_SMALL = "REJECTION_WICK_TOO_SMALL"
    STRUCTURE_NOT_AVAILABLE = "STRUCTURE_NOT_AVAILABLE"
    STRUCTURE_NOT_CONFIRMED = "STRUCTURE_NOT_CONFIRMED"
    CONFIRMATION_TIMEOUT = "CONFIRMATION_TIMEOUT"
    CONFIRMATION_NOT_VALID = "CONFIRMATION_NOT_VALID"
    SETUP_EXTREME_INVALIDATED = "SETUP_EXTREME_INVALIDATED"
    SWEEP_EXTREME_INVALIDATED = "SETUP_EXTREME_INVALIDATED"
    DUPLICATE_SETUP = "DUPLICATE_SETUP"
    H1_DIRECTION_REJECTED = "H1_DIRECTION_REJECTED"
    NO_VALID_TARGET = "NO_VALID_TARGET"
    INSUFFICIENT_TARGET_SPACE = "INSUFFICIENT_TARGET_SPACE"
    RR_BELOW_4 = "RR_BELOW_4"
    SPREAD_TOO_HIGH = "SPREAD_TOO_HIGH"
    MINIMUM_VOLUME_EXCEEDS_RISK = "MINIMUM_VOLUME_EXCEEDS_RISK"
    NEWS_BLOCKED = "NEWS_BLOCKED"
    RISK_BUDGET_EXHAUSTED = "RISK_BUDGET_EXHAUSTED"
    MARKET_CLOSED = "MARKET_CLOSED"
    FEED_STALE = "FEED_STALE"
    DATA_INCOMPLETE = "DATA_INCOMPLETE"
    EXECUTION_ERROR = "EXECUTION_ERROR"
    LIMIT_PRICE_ALREADY_CROSSED = "LIMIT_PRICE_ALREADY_CROSSED"
    CORRECTIVE_RR_BREACH = "CORRECTIVE_RR_BREACH"
    RR_BELOW_2 = "RR_BELOW_2"
    NO_VALID_SMC_ZONE = "NO_VALID_SMC_ZONE"
    NO_DISPLACEMENT = "NO_DISPLACEMENT"
    ZONE_ALREADY_MITIGATED = "ZONE_ALREADY_MITIGATED"
    PENDING_ORDER_EXPIRED = "PENDING_ORDER_EXPIRED"
    PENDING_ORDER_CANCELLED = "PENDING_ORDER_CANCELLED"
    OUTSIDE_TRADING_WINDOW = "OUTSIDE_TRADING_WINDOW"
    TARGET_LIQUIDITY_CONSUMED = "TARGET_LIQUIDITY_CONSUMED"


class SetupState(str, Enum):
    INITIALIZING = "INITIALIZING"
    DATA_UNAVAILABLE = "DATA_UNAVAILABLE"
    MARKET_CLOSED = "MARKET_CLOSED"
    SCANNING = "SCANNING"
    WAITING_LIQUIDITY_SWEEP = "WAITING_LIQUIDITY_SWEEP"
    SWEEP_DETECTED = "SWEEP_DETECTED"
    REJECTION_DETECTED = "REJECTION_DETECTED"
    WAITING_RECLAIM = "WAITING_RECLAIM"
    RECLAIM_CONFIRMED = "RECLAIM_CONFIRMED"
    WAITING_CONFIRMATION = "WAITING_CONFIRMATION"
    CONFIRMATION_DETECTED = "CONFIRMATION_DETECTED"
    WAITING_MSS = "WAITING_MSS"
    MSS_CONFIRMED = "MSS_CONFIRMED"
    WAITING_DISPLACEMENT = "WAITING_DISPLACEMENT"
    WAITING_FVG = "WAITING_FVG"
    FVG_OB_READY = "FVG_OB_READY"
    WAITING_RETEST = "WAITING_RETEST"
    RETEST_DETECTED = "RETEST_DETECTED"
    WAITING_TRIGGER = "WAITING_TRIGGER"
    VALIDATING_TRADE = "VALIDATING_TRADE"
    READY_TO_EXECUTE = "READY_TO_EXECUTE"
    PENDING_LIMIT_EMITTED = "PENDING_LIMIT_EMITTED"
    ORDER_SUBMITTED = "ORDER_SUBMITTED"
    POSITION_OPEN = "POSITION_OPEN"
    POSITION_CLOSED = "POSITION_CLOSED"
    SETUP_INVALIDATED = "SETUP_INVALIDATED"
    SETUP_EXPIRED = "SETUP_EXPIRED"
    NEWS_BLOCKED = "NEWS_BLOCKED"
    RISK_BLOCKED = "RISK_BLOCKED"
    EXECUTION_ERROR = "EXECUTION_ERROR"
    PAUSED = "PAUSED"


class CloseReason(str, Enum):
    TP = "TP"
    SL = "SL"
    WEEKLY_CLOSE = "CIERRE_SEMANAL"
    MANUAL_CLOSE = "CIERRE_MANUAL"
    CORRECTIVE_NO_PROTECTION = "CORRECTIVO_SIN_PROTECCION"
    CORRECTIVE_EXECUTION_ERROR = "CORRECTIVO_ERROR_EJECUCION"
    CORRECTIVE_RISK_EXCEEDED = "CORRECTIVO_RIESGO_EXCEDIDO"
    CORRECTIVE_SLTP_FAILED = "CORRECTIVO_SLTP_FALLIDO"
    CORRECTIVE_RR_BREACH = "CORRECTIVO_RR_INSUFICIENTE"
    OTHER = "OTRO"


@dataclass(frozen=True)
class Bar:
    symbol: str
    timeframe: str
    open_time: int  # epoch UTC seconds
    close_time: int  # epoch UTC seconds
    open: float
    high: float
    low: float
    close: float
    tick_volume: int = 0
    spread: int = 0


@dataclass(frozen=True)
class QuoteTick:
    symbol: str
    time_utc: float
    time_msc_utc: int
    bid: float
    ask: float
    raw_time_msc: int = 0
    server_offset_seconds: int = 0

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return self.ask - self.bid


@dataclass(frozen=True)
class SymbolSpec:
    symbol: str
    broker_symbol: str
    digits: int
    point: float
    trade_tick_size: float
    trade_tick_value: float
    trade_tick_value_profit: float
    trade_tick_value_loss: float
    trade_contract_size: float
    volume_min: float
    volume_max: float
    volume_step: float
    trade_stops_level: int
    trade_freeze_level: int
    trade_mode: int
    filling_mode: int
    swap_long: float = 0.0
    swap_short: float = 0.0
    swap_mode: int = 0
    currency_profit: str = "USD"


@dataclass
class LiquidityLevel:
    level_id: str
    symbol: str
    level_type: str  # PDH, PDL, ASIA_HIGH, ..., M15_SWING_HIGH, M15_SWING_LOW, M15_EQUAL_HIGHS, M15_EQUAL_LOWS
    direction_side: str  # HIGH | LOW
    price: float
    formed_at_utc: int
    available_from_utc: int
    origin_session: str
    operational_date: str
    status: LevelStatus = LevelStatus.AVAILABLE
    reached_at_utc: int | None = None
    swept_at_utc: int | None = None
    consumed_at_utc: int | None = None
    invalidated_at_utc: int | None = None
    expired_at_utc: int | None = None
    invalidation_reason: str = ""
    merged_labels: list[str] = field(default_factory=list)
    associated_setups: list[str] = field(default_factory=list)
    category: str = "SESSION"  # DAILY | SESSION | M15_STRUCTURE | M15_EQUAL_LEVELS | H1_STRUCTURE | H4_STRUCTURE
    liquidity_scope: str = "EXTERNAL"  # EXTERNAL | INTERNAL
    zone_low: float | None = None
    zone_high: float | None = None
    confirmed_at_utc: int | None = None
    expires_at_utc: int | None = None
    constituent_pivots: list[dict[str, Any]] = field(default_factory=list)
    last_left_zone_at_utc: int | None = None

    def effective_zone(self) -> tuple[float, float]:
        lo = float(self.zone_low if self.zone_low is not None else self.price)
        hi = float(self.zone_high if self.zone_high is not None else self.price)
        return (min(lo, hi), max(lo, hi))

    def to_dict(self) -> dict[str, Any]:
        zlo, zhi = self.effective_zone()
        return {
            "level_id": self.level_id,
            "symbol": self.symbol,
            "level_type": self.level_type,
            "direction_side": self.direction_side,
            "price": self.price,
            "formed_at_utc": self.formed_at_utc,
            "available_from_utc": self.available_from_utc,
            "confirmed_at_utc": self.confirmed_at_utc or self.formed_at_utc,
            "expires_at_utc": self.expires_at_utc,
            "origin_session": self.origin_session,
            "operational_date": self.operational_date,
            "category": self.category,
            "liquidity_scope": self.liquidity_scope,
            "zone_low": zlo,
            "zone_high": zhi,
            "constituent_pivots": list(self.constituent_pivots),
            "status": self.status.value,
            "reached_at_utc": self.reached_at_utc,
            "swept_at_utc": self.swept_at_utc,
            "consumed_at_utc": self.consumed_at_utc,
            "invalidated_at_utc": self.invalidated_at_utc,
            "expired_at_utc": self.expired_at_utc,
            "invalidation_reason": self.invalidation_reason,
            "merged_labels": list(self.merged_labels) if self.merged_labels else [self.level_type],
            "associated_setups": list(self.associated_setups),
        }


@dataclass(frozen=True)
class Pivot:
    symbol: str
    timeframe: str
    kind: str  # HIGH | LOW
    price: float
    bar_open_time: int
    bar_close_time: int
    confirmed_at_utc: int


@dataclass(frozen=True)
class H1StructureSnapshot:
    symbol: str
    as_of_utc: int
    bias: StructureBias
    swing_highs: list[Pivot]
    swing_lows: list[Pivot]
    reason: str
