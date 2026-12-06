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


ENGINE_VERSION = "1.1.0"


class ModalityId(str, Enum):
    GOLD_LIQUIDITY_TREND = "GOLD_LIQUIDITY_TREND"
    GOLD_LIQUIDITY_FREE = "GOLD_LIQUIDITY_FREE"
    NASDAQ_OPENING_RANGE = "NASDAQ_OPENING_RANGE"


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
    ALREADY_CONSUMED = "ALREADY_CONSUMED"
    CROSS_NOT_CONFIRMED = "CROSS_NOT_CONFIRMED"
    SWEEP_NOT_CONFIRMED = "SWEEP_NOT_CONFIRMED"
    RECLAIM_TIMEOUT = "RECLAIM_TIMEOUT"
    STRUCTURE_NOT_AVAILABLE = "STRUCTURE_NOT_AVAILABLE"
    STRUCTURE_NOT_CONFIRMED = "STRUCTURE_NOT_CONFIRMED"
    CONFIRMATION_TIMEOUT = "CONFIRMATION_TIMEOUT"
    SWEEP_EXTREME_INVALIDATED = "SWEEP_EXTREME_INVALIDATED"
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


class SetupState(str, Enum):
    INITIALIZING = "INITIALIZING"
    DATA_UNAVAILABLE = "DATA_UNAVAILABLE"
    MARKET_CLOSED = "MARKET_CLOSED"
    SCANNING = "SCANNING"
    WAITING_LIQUIDITY_SWEEP = "WAITING_LIQUIDITY_SWEEP"
    SWEEP_DETECTED = "SWEEP_DETECTED"
    WAITING_RECLAIM = "WAITING_RECLAIM"
    RECLAIM_CONFIRMED = "RECLAIM_CONFIRMED"
    WAITING_CONFIRMATION = "WAITING_CONFIRMATION"
    CONFIRMATION_DETECTED = "CONFIRMATION_DETECTED"
    WAITING_MSS = "WAITING_MSS"
    MSS_CONFIRMED = "MSS_CONFIRMED"
    WAITING_RETEST = "WAITING_RETEST"
    RETEST_DETECTED = "RETEST_DETECTED"
    WAITING_TRIGGER = "WAITING_TRIGGER"
    VALIDATING_TRADE = "VALIDATING_TRADE"
    READY_TO_EXECUTE = "READY_TO_EXECUTE"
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
    level_type: str  # PDH, PDL, ASIA_HIGH, ASIA_LOW, LONDON_HIGH, LONDON_LOW, NY_HIGH, NY_LOW, PREV_RTH_HIGH, PREV_RTH_LOW, OVERNIGHT_HIGH, OVERNIGHT_LOW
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "level_id": self.level_id,
            "symbol": self.symbol,
            "level_type": self.level_type,
            "direction_side": self.direction_side,
            "price": self.price,
            "formed_at_utc": self.formed_at_utc,
            "available_from_utc": self.available_from_utc,
            "origin_session": self.origin_session,
            "operational_date": self.operational_date,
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
