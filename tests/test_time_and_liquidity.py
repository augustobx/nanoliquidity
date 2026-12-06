"""Pruebas de zonas horarias IANA, DST, timestamps MT5, sesiones, PDH/PDL, consolidación y pivotes."""

from __future__ import annotations

from datetime import datetime

from nanoliquidity.liquidity import classify_h1_structure, compute_sessions_and_liquidity, detect_pivots
from nanoliquidity.models import StructureBias
from nanoliquidity.time_utils import (
    TZ_ARG,
    TZ_NY,
    UTC,
    arg_day_bounds,
    broker_operational_day,
    mt5_server_ts_to_utc,
    pepperstone_server_offset_seconds,
    session_window_utc,
    utc_to_mt5_server_dt,
)
from tests.conftest import make_bar


def test_mt5_server_dst_alignment():
    # Invierno US (EST = UTC-5 -> Pepperstone = UTC+2)
    winter_utc = datetime(2026, 12, 4, 14, 30, tzinfo=UTC)
    assert pepperstone_server_offset_seconds(winter_utc) == 7200
    srv_winter = utc_to_mt5_server_dt(winter_utc)
    assert srv_winter.hour == 16 and srv_winter.minute == 30
    assert mt5_server_ts_to_utc(int(srv_winter.timestamp())) == int(winter_utc.timestamp())

    # Verano US (EDT = UTC-4 -> Pepperstone = UTC+3)
    summer_utc = datetime(2026, 7, 15, 13, 30, tzinfo=UTC)
    assert pepperstone_server_offset_seconds(summer_utc) == 10800
    srv_summer = utc_to_mt5_server_dt(summer_utc)
    assert srv_summer.hour == 16 and srv_summer.minute == 30
    assert mt5_server_ts_to_utc(int(srv_summer.timestamp())) == int(summer_utc.timestamp())

    # 28 de octubre 2026 (entre cambio DST europeo Oct 25 y estadounidense Nov 1 -> sigue siendo +3h)
    between_utc = datetime(2026, 10, 28, 13, 30, tzinfo=UTC)
    assert pepperstone_server_offset_seconds(between_utc) == 10800


def test_arg_day_bounds_and_broker_rollover():
    # 02:30 UTC es 23:30 ART del día anterior
    dt = datetime(2026, 12, 5, 2, 30, tzinfo=UTC)
    start_u, end_u, d_str = arg_day_bounds(dt)
    assert d_str == "2026-12-04"
    assert start_u == int(datetime(2026, 12, 4, 3, 0, tzinfo=UTC).timestamp())
    assert end_u - start_u == 86400

    # Rollover 17:00 NY: 16:50 NY pertenece al día actual; 17:05 NY al día operativo siguiente
    t1 = int(datetime(2026, 12, 3, 16, 50, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    t2 = int(datetime(2026, 12, 3, 17, 5, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    assert broker_operational_day(t1) == "2026-12-03"
    assert broker_operational_day(t2) == "2026-12-04"


def test_pivots_no_lookahead_and_h1_classification():
    t0 = int(datetime(2026, 12, 3, 0, 0, tzinfo=UTC).timestamp())
    # Construir serie H1 con: SL1(100), SH1(110), SL2(104), SH2(115) -> Alcista
    prices = [
        (105, 106, 102, 104),  # 0
        (104, 105, 101, 102),  # 1
        (102, 103, 100, 101),  # 2 -> SL1 = 100 (confirmado al cierre de vela 4)
        (101, 106, 101, 105),  # 3
        (105, 108, 104, 107),  # 4
        (107, 110, 106, 109),  # 5 -> SH1 = 110 (confirmado al cierre de vela 7)
        (109, 109, 107, 108),  # 6
        (108, 108, 105, 106),  # 7
        (106, 107, 104, 105),  # 8 -> SL2 = 104 (confirmado al cierre de vela 10)
        (105, 109, 105, 108),  # 9
        (108, 112, 108, 111),  # 10
        (111, 115, 110, 114),  # 11 -> SH2 = 115 (confirmado al cierre de vela 13)
        (114, 114, 111, 112),  # 12
        (112, 113, 110, 111),  # 13
    ]
    bars = [make_bar("XAUUSD", "H1", t0 + i * 3600, *p) for i, p in enumerate(prices)]

    # Antes del cierre de la vela 13, SH2 NO debe estar confirmado (indeterminada por tener solo 1 SH)
    snap_before = classify_h1_structure(bars, as_of_utc=bars[12].close_time)
    assert snap_before.bias == StructureBias.INDETERMINATE

    # Al cierre de la vela 13, SH2 queda confirmado -> ALCISTA
    snap_after = classify_h1_structure(bars, as_of_utc=bars[13].close_time)
    assert snap_after.bias == StructureBias.BULLISH


def test_sessions_pdh_pdl_and_one_tick_consolidation():
    # Simular velas M5 de un día operativo previo completo (jueves 2026-12-03) + inicio viernes 2026-12-04
    start_prev = int(datetime(2026, 12, 2, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    end_curr = int(datetime(2026, 12, 4, 12, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    bars = []
    t = start_prev
    while t < end_curr:
        # Precio base 3700, máximo exacto 3750.00 durante NY previa
        ny_dt = datetime.fromtimestamp(t, tz=UTC).astimezone(TZ_NY)
        if ny_dt.date().isoformat() == "2026-12-03" and 8 <= ny_dt.hour < 11:
            bars.append(make_bar("XAUUSD", "M5", t, 3720.0, 3750.00, 3710.0, 3730.0))
        elif ny_dt.date().isoformat() == "2026-12-04" and ny_dt.hour == 9 and ny_dt.minute == 0:
            # Sesión NY actual en formación (08:30-11:30 NY)
            bars.append(make_bar("XAUUSD", "M5", t, 3730.0, 3740.0, 3725.0, 3735.0))
        else:
            bars.append(make_bar("XAUUSD", "M5", t, 3715.0, 3730.0, 3705.0, 3720.0))
        t += 300

    # Evaluar a las 10:00 NY del 2026-12-04 (NY actual todavía en formación!)
    now_utc = int(datetime(2026, 12, 4, 10, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    sessions, levels = compute_sessions_and_liquidity("XAUUSD", bars, now_utc, tick_size=0.01, consolidate_ticks=1)

    forming_ny = [s for s in sessions if s.session_name == "NUEVA_YORK" and s.status == "FORMING"]
    assert len(forming_ny) == 1

    # PDH (3750.00) coincide dentro de 1 tick con NY_HIGH del día previo (3750.00) -> consolidado conservando etiquetas
    highs_3750 = [l for l in levels if l.direction_side == "HIGH" and abs(l.price - 3750.00) <= 0.01]
    assert len(highs_3750) == 1
    assert "PDH" in highs_3750[0].merged_labels
    assert "NY_HIGH" in highs_3750[0].merged_labels
