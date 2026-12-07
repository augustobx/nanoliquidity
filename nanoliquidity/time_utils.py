"""Utilidades de tiempo con zonas horarias IANA y conversión verificada de timestamps MT5."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
TZ_ARG = ZoneInfo("America/Argentina/Buenos_Aires")
TZ_NY = ZoneInfo("America/New_York")
TZ_LONDON = ZoneInfo("Europe/London")
TZ_TOKYO = ZoneInfo("Asia/Tokyo")


TIMEFRAME_SECONDS: dict[str, int] = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
}


def pepperstone_server_offset_seconds(dt_utc: datetime) -> int:
    """Calcula el desfase del servidor MT5 de Pepperstone respecto a UTC.

    Verificación empírica en Pepperstone-Demo (julio, octubre entre cambio europeo y
    estadounidense, y diciembre 2026): el servidor MT5 alinea su medianoche con el cierre
    de Nueva York a las 17:00 America/New_York, manteniendo un desfase fijo de +7 horas
    sobre la hora local de Nueva York (+2h en EST invierno y +3h en EDT verano).
    """
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=UTC)
    ny_offset = dt_utc.astimezone(TZ_NY).utcoffset()
    ny_seconds = int(ny_offset.total_seconds()) if ny_offset is not None else -18000
    return 7 * 3600 + ny_seconds


def mt5_server_ts_to_utc(server_epoch: int | float) -> int:
    """Convierte un epoch devuelto por MetaTrader5 (hora del servidor codificada como naive UTC) a epoch UTC real."""
    naive_as_utc = datetime.fromtimestamp(float(server_epoch), tz=UTC)
    # Primera aproximación usando el offset en naive_as_utc y refinamiento de un paso para límites DST
    offset1 = pepperstone_server_offset_seconds(naive_as_utc)
    approx_utc = naive_as_utc - timedelta(seconds=offset1)
    offset2 = pepperstone_server_offset_seconds(approx_utc)
    return int(round(float(server_epoch) - offset2))


def mt5_server_msc_to_utc_msc(server_msc: int) -> int:
    """Convierte un timestamp en milisegundos del servidor MT5 a milisegundos UTC reales."""
    utc_sec = mt5_server_ts_to_utc(server_msc // 1000)
    return utc_sec * 1000 + (server_msc % 1000)


def utc_to_mt5_server_dt(dt_utc: datetime) -> datetime:
    """Convierte un datetime UTC real al datetime naive-UTC que espera MetaTrader5 Python API."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=UTC)
    offset = pepperstone_server_offset_seconds(dt_utc)
    return (dt_utc + timedelta(seconds=offset)).replace(tzinfo=UTC)


def arg_day_bounds(dt_utc: datetime) -> tuple[int, int, str]:
    """Devuelve (inicio_utc, fin_utc, fecha_arg_iso) para la jornada contable Argentina (00:00 ART)."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=UTC)
    local = dt_utc.astimezone(TZ_ARG)
    start_local = datetime.combine(local.date(), time(0, 0), tzinfo=TZ_ARG)
    end_local = start_local + timedelta(days=1)
    return int(start_local.astimezone(UTC).timestamp()), int(end_local.astimezone(UTC).timestamp()), local.date().isoformat()


def arg_date_bounds(day_date: date) -> tuple[int, int]:
    """Devuelve (inicio_utc, fin_utc) para una fecha calendario en Argentina."""
    start_local = datetime.combine(day_date, time(0, 0), tzinfo=TZ_ARG)
    end_local = start_local + timedelta(days=1)
    return int(start_local.astimezone(UTC).timestamp()), int(end_local.astimezone(UTC).timestamp())


def format_arg(ts_utc: int | float) -> str:
    """Formatea un epoch UTC en hora legible de Argentina."""
    return datetime.fromtimestamp(float(ts_utc), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")


def session_window_utc(local_day: date, start_hhmm: str, end_hhmm: str, tz: ZoneInfo) -> tuple[int, int]:
    """Construye una ventana [inicio_utc, fin_utc) usando zona horaria IANA con manejo automático de DST."""
    sh, sm = (int(x) for x in start_hhmm.split(":"))
    eh, em = (int(x) for x in end_hhmm.split(":"))
    start_dt = datetime.combine(local_day, time(sh, sm), tzinfo=tz)
    end_dt = datetime.combine(local_day, time(eh, em), tzinfo=tz)
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    return int(start_dt.astimezone(UTC).timestamp()), int(end_dt.astimezone(UTC).timestamp())


def broker_operational_day(ts_utc: int | float) -> str:
    """Determina la fecha operativa del broker (rollover diario a las 17:00 America/New_York).

    Las barras desde las 17:00 NY inclusive pertenecen al día operativo siguiente (cuando es
    domingo 17:00 NY corresponde al lunes operativo).
    """
    dt_ny = datetime.fromtimestamp(float(ts_utc), tz=UTC).astimezone(TZ_NY)
    op_date = dt_ny.date()
    if dt_ny.hour >= 17:
        op_date = op_date + timedelta(days=1)
    # Si cae sábado (post-cierre viernes o mantenimiento) o domingo antes de apertura 17:00 NY, se asigna al viernes/lunes según corresponda
    if dt_ny.weekday() == 5:  # Sábado
        op_date = dt_ny.date() - timedelta(days=1)
    elif dt_ny.weekday() == 6 and dt_ny.hour < 17:  # Domingo antes 17:00 NY
        op_date = dt_ny.date() - timedelta(days=2)
    return op_date.isoformat()


def us_observed_holiday(day_date: date) -> str | None:
    """Detecta feriados principales del mercado bursátil estadounidense (NYSE/NASDAQ).

    Sirve como respaldo estructural determinista junto con el calendario económico y los
    datos de mercado del broker.
    """
    y, m, d = day_date.year, day_date.month, day_date.day
    if day_date.weekday() >= 5:
        return "FIN_DE_SEMANA"

    def observed(dt: date) -> date:
        if dt.weekday() == 5:
            return dt - timedelta(days=1)
        if dt.weekday() == 6:
            return dt + timedelta(days=1)
        return dt

    # Año Nuevo (1 ene), Juneteenth (19 jun), Independencia (4 jul), Navidad (25 dic)
    for hm, hd, name in (
        (1, 1, "NEW_YEARS_DAY"),
        (6, 19, "JUNETEENTH"),
        (7, 4, "INDEPENDENCE_DAY"),
        (12, 25, "CHRISTMAS_DAY"),
    ):
        if day_date == observed(date(y, hm, hd)):
            return name

    # MLK Day: 3er lunes de enero
    if m == 1 and day_date.weekday() == 0 and 15 <= d <= 21:
        return "MLK_DAY"
    # Presidents Day: 3er lunes de febrero
    if m == 2 and day_date.weekday() == 0 and 15 <= d <= 21:
        return "PRESIDENTS_DAY"
    # Memorial Day: último lunes de mayo
    if m == 5 and day_date.weekday() == 0 and d >= 25:
        return "MEMORIAL_DAY"
    # Labor Day: 1er lunes de septiembre
    if m == 9 and day_date.weekday() == 0 and d <= 7:
        return "LABOR_DAY"
    # Thanksgiving: 4to jueves de noviembre
    if m == 11 and day_date.weekday() == 3 and 22 <= d <= 28:
        return "THANKSGIVING"
    # Good Friday (algoritmo anónimo gregoriano para Pascua)
    a = y % 19
    b = y // 100
    c = y % 100
    dd = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - dd - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    mm = (a + 11 * h + 22 * l) // 451
    easter_month = (h + l - 7 * mm + 114) // 31
    easter_day = ((h + l - 7 * mm + 114) % 31) + 1
    good_friday = date(y, easter_month, easter_day) - timedelta(days=2)
    if day_date == good_friday:
        return "GOOD_FRIDAY"
    return None


def us_known_early_close_ny(day_date: date) -> dict[str, str] | None:
    """Devuelve cierres anticipados estadounidenses conocidos (ej. Black Friday / vísperas festivas)."""
    y, m, d = day_date.year, day_date.month, day_date.day
    # Viernes después de Thanksgiving (Black Friday)
    if m == 11 and day_date.weekday() == 4 and 23 <= d <= 29:
        return {"XAUUSD": "14:45", "NAS100": "13:15"}
    # Víspera del 4 de julio (3 de julio si es lunes-jueves)
    if m == 7 and d == 3 and day_date.weekday() < 4:
        return {"XAUUSD": "14:45", "NAS100": "13:15"}
    # Nochebuena (24 dic si cae día hábil)
    if m == 12 and d == 24 and day_date.weekday() < 5:
        return {"XAUUSD": "13:45", "NAS100": "13:15"}
    return None


def expected_operational_day_window_utc(
    symbol: str,
    op_date: date,
    calendar_holidays: set[date] | None = None,
) -> tuple[bool, int, int, int, str]:
    """Calcula la ventana esperada (UTC) y barras M5 esperadas para una jornada operativa del broker.

    Retorna: (is_holiday, open_utc, close_utc, expected_m5_bars, reason).
    La jornada normal corre desde las 18:00 NY del día previo (incl. domingo apertura) hasta
    17:00 NY (o 16:45/early close los viernes/vísperas conocidas).
    """
    if op_date.weekday() >= 5:
        return True, 0, 0, 0, "FIN_DE_SEMANA"
    obs_hol = us_observed_holiday(op_date)
    if (obs_hol and obs_hol != "FIN_DE_SEMANA") or (calendar_holidays and op_date in calendar_holidays):
        return True, 0, 0, 0, f"FERIADO ({obs_hol or 'CALENDARIO'})"

    prev_cal = op_date - timedelta(days=1)
    # Domingo si op_date es lunes -> apertura 18:00 NY del domingo; martes..viernes -> 18:00 NY día previo
    open_dt = datetime.combine(prev_cal, time(18, 0), tzinfo=TZ_NY)
    early_map = us_known_early_close_ny(op_date)
    if early_map and symbol in early_map:
        hh, mm = (int(x) for x in early_map[symbol].split(":"))
        close_dt = datetime.combine(op_date, time(hh, mm), tzinfo=TZ_NY)
        rsn = f"CIERRE_ANTICIPADO ({early_map[symbol]} NY)"
    elif op_date.weekday() == 4:
        close_dt = datetime.combine(op_date, time(16, 45), tzinfo=TZ_NY)
        rsn = "JORNADA_VIERNES"
    else:
        close_dt = datetime.combine(op_date, time(17, 0), tzinfo=TZ_NY)
        rsn = "JORNADA_NORMAL"

    o_u = int(open_dt.astimezone(UTC).timestamp())
    c_u = int(close_dt.astimezone(UTC).timestamp())
    expected_m5 = max(0, (c_u - o_u) // 300)
    return False, o_u, c_u, expected_m5, rsn


def resolve_orb_effective_end_utc(
    op_date: date,
    configured_end_ny: str = "16:00",
    symbol: str = "NAS100",
    calendar_holidays: set[date] | None = None,
) -> tuple[bool, int, str]:
    """Determina el cierre efectivo de la ventana ORB de NAS100 adaptado a 16:00 NY, feriados y cierres anticipados."""
    obs_hol = us_observed_holiday(op_date)
    if op_date.weekday() >= 5 or (obs_hol and obs_hol != "FIN_DE_SEMANA") or (calendar_holidays and op_date in calendar_holidays):
        return True, 0, f"FERIADO ({obs_hol or 'FIN_DE_SEMANA/CALENDARIO'})"

    hh, mm = (int(x) for x in configured_end_ny.split(":"))
    target_close_str = configured_end_ny
    early_map = us_known_early_close_ny(op_date)
    if early_map and symbol in early_map:
        eh, em = (int(x) for x in early_map[symbol].split(":"))
        if eh * 60 + em < hh * 60 + mm:
            hh, mm = eh, em
            target_close_str = early_map[symbol]

    end_dt = datetime.combine(op_date, time(hh, mm), tzinfo=TZ_NY)
    return False, int(end_dt.astimezone(UTC).timestamp()), target_close_str


def is_xauusd_active_session_session_name(ts_utc: int) -> str:
    """Clasifica la sesión principal de una operación para analítica por horario."""
    dt_ny = datetime.fromtimestamp(ts_utc, tz=UTC).astimezone(TZ_NY)
    dt_lon = datetime.fromtimestamp(ts_utc, tz=UTC).astimezone(TZ_LONDON)
    dt_tok = datetime.fromtimestamp(ts_utc, tz=UTC).astimezone(TZ_TOKYO)
    if time(8, 30) <= dt_ny.time() < time(16, 0):
        return "NUEVA_YORK"
    if time(8, 0) <= dt_lon.time() < time(16, 30):
        return "LONDRES"
    if time(9, 0) <= dt_tok.time() < time(18, 0):
        return "ASIA"
    return "FUERA_DE_SESION"
