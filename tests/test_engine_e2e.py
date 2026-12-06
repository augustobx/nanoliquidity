"""Prueba integral E2E del motor NanoLiquidity: MONITOR_ONLY, DEMO_ORDERS, V1/V2/V3, reinicio y reconciliación."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from nanoliquidity.accounting import AccountingService
from nanoliquidity.engine import NanoLiquidityEngine
from nanoliquidity.time_utils import TZ_NY, UTC, utc_to_mt5_server_dt
from tests.conftest import make_bar


def _seed_calendar_ok(engine: NanoLiquidityEngine, now_u: int) -> None:
    iso = datetime.fromtimestamp(now_u, tz=UTC).isoformat()
    with engine.db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO news_health VALUES(1,'FAIRECONOMY_FF_JSON','OK',?,?,?,?,0,'OK')",
            (iso, iso, now_u - 86400, now_u + 86400),
        )
    engine.last_calendar_refresh_utc = now_u


def test_engine_e2e_monitor_only_then_demo_orders_and_restart_reconciliation(temp_env):
    _, cfg_path, cfg, gw = temp_env

    # Construir entorno miércoles 2026-12-03 -> jueves 2026-12-04 10:00 NY
    prev_day_start = int(datetime(2026, 12, 2, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    t_now = int(datetime(2026, 12, 4, 9, 50, tzinfo=TZ_NY).astimezone(UTC).timestamp())

    # H1 bajista para XAUUSD (>= 20 velas cerradas previas, LH y LL) -> V1 bloqueará BUY, V2 ejecutará BUY
    h1_t0 = (t_now - 3600) - 22 * 3600
    h1_seq = [(3720, 3722, 3718, 3720)] * 8 + [
        (3720, 3722, 3718, 3719), (3719, 3724, 3718, 3723), (3723, 3730, 3722, 3728),  # SH1=3730
        (3728, 3728, 3720, 3721), (3721, 3722, 3716, 3717), (3717, 3718, 3710, 3712),  # SL1=3710
        (3712, 3716, 3711, 3715), (3715, 3720, 3714, 3719), (3719, 3725, 3718, 3722),  # SH2=3725
        (3722, 3723, 3714, 3715), (3715, 3716, 3708, 3709), (3709, 3710, 3700, 3702),  # SL2=3700
        (3702, 3705, 3701, 3704), (3704, 3706, 3701, 3703),
    ]
    h1_bars = [make_bar("XAUUSD", "H1", h1_t0 + i * 3600, *p) for i, p in enumerate(h1_seq)]

    # M5 XAUUSD: día previo entre 3700.0 y 3750.0 (PDL=3700.0, PDH=3750.0)
    m5_bars = []
    t = prev_day_start
    while t < t_now - 9 * 300:
        m5_bars.append(make_bar("XAUUSD", "M5", t, 3720.0, 3750.0, 3700.0, 3715.0))
        t += 300
    # Últimas velas M5 antes del barrido formando swing high en 3704.8
    sw_seq = [
        (3702.0, 3703.0, 3701.0, 3702.5),
        (3702.5, 3704.0, 3702.0, 3703.5),
        (3703.5, 3704.8, 3703.0, 3704.0),  # SH M5 = 3704.8
        (3704.0, 3704.5, 3701.5, 3702.0),
        (3702.0, 3703.0, 3700.5, 3701.0),
        (3701.0, 3702.0, 3700.2, 3700.5),
    ]
    for i, p in enumerate(sw_seq):
        m5_bars.append(make_bar("XAUUSD", "M5", t_now - (9 - i) * 300, *p))

    m15_bars = [make_bar("XAUUSD", "M15", t_now - (20 - i) * 900, 3710.0, 3720.0, 3705.0, 3712.0) for i in range(20)]
    m1_bars = [make_bar("XAUUSD", "M1", (t_now - 3 * 300) - (40 - i) * 60, 3701.0, 3702.0, 3700.5, 3701.2) for i in range(40)]

    # NAS100: barras mínimas válidas
    nas_m5 = [make_bar("NAS100", "M5", t_now - (40 - i) * 300, 27060.0, 27080.0, 27050.0, 27070.0) for i in range(40)]
    nas_m15 = [make_bar("NAS100", "M15", t_now - (20 - i) * 900, 27060.0, 27080.0, 27050.0, 27070.0) for i in range(20)]
    nas_m1 = [make_bar("NAS100", "M1", t_now - (40 - i) * 60, 27065.0, 27085.0, 27055.0, 27075.0) for i in range(40)]

    gw.bars[("XAUUSD", "H1")] = h1_bars
    gw.bars[("XAUUSD", "M15")] = m15_bars
    gw.bars[("XAUUSD", "M5")] = m5_bars
    gw.bars[("XAUUSD", "M1")] = m1_bars
    gw.bars[("NAS100", "M15")] = nas_m15
    gw.bars[("NAS100", "M5")] = nas_m5
    gw.bars[("NAS100", "M1")] = nas_m1

    from nanoliquidity.models import QuoteTick
    gw.now_utc = t_now - 3 * 300
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3700.4, 3700.5)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27074.5, 27075.0)

    # 1) Iniciar en MONITOR_ONLY (nunca envía órdenes)
    eng = NanoLiquidityEngine(cfg_path, gw=gw, demo_orders_authorized=False)
    eng.startup(now_utc=gw.now_utc)
    _seed_calendar_ok(eng, gw.now_utc)
    eng.run_once(now_utc=gw.now_utc)

    # Agregar barrido + reclaim M5 en XAUUSD
    b_sweep = make_bar("XAUUSD", "M5", t_now - 3 * 300, 3700.5, 3701.2, 3698.5, 3700.8)  # sweep PDL 3700.0 + reclaim
    m5_bars.append(b_sweep)

    gw.now_utc = b_sweep.close_time
    for k in range(5):
        m1_bars.append(make_bar("XAUUSD", "M1", b_sweep.open_time + k * 60, 3700.2, 3701.0, 3699.5, 3700.6))
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3700.7, 3700.8)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27074.5, 27075.0)
    eng.run_once(now_utc=gw.now_utc)

    # Velas M1 después del reclaim formando pivote HIGH 2+2 (3702.5) y rompiendo al cierre 6 en MONITOR_ONLY -> 0 órdenes
    for k, px in enumerate([
        (3700.8, 3701.4, 3700.6, 3701.2),
        (3701.2, 3701.9, 3701.0, 3701.7),
        (3701.7, 3702.5, 3701.5, 3702.0),
        (3702.0, 3702.2, 3701.2, 3701.4),
        (3701.4, 3701.9, 3701.1, 3701.7),
    ]):
        m1_bars.append(make_bar("XAUUSD", "M1", b_sweep.close_time + k * 60, *px))
    gw.now_utc = b_sweep.close_time + 5 * 60
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3701.6, 3701.7)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27074.5, 27075.0)
    eng.run_once(now_utc=gw.now_utc)

    m1_trig = make_bar("XAUUSD", "M1", b_sweep.close_time + 5 * 60, 3701.7, 3703.4, 3701.6, 3703.2)
    m1_bars.append(m1_trig)
    gw.now_utc = m1_trig.close_time
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3703.1, 3703.2)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27074.5, 27075.0)
    eng.run_once(now_utc=gw.now_utc)

    assert len(gw.positions) == 0  # MONITOR_ONLY nunca envía órdenes!
    comp = AccountingService(eng.db).get_comparisons_report("all")
    # V1 rechazada exclusivamente por H1, V2 aceptada
    assert comp["v1_v2_common_signals"]["common_count"] == 1
    assert comp["v1_v2_common_signals"]["v1_accepted_common"] == 0
    assert comp["v1_v2_common_signals"]["v2_accepted_common"] == 1
    assert comp["v1_v2_common_signals"]["rejected_only_by_h1_count"] == 1

    # 2) Ahora habilitar explícitamente DEMO_ORDERS en otro ciclo con nuevo nivel -> ejecuta en MT5
    eng.shutdown()
    eng2 = NanoLiquidityEngine(cfg_path, gw=gw, demo_orders_authorized=True)
    eng2.startup(now_utc=gw.now_utc)
    _seed_calendar_ok(eng2, gw.now_utc)

    # Simular un feed obsoleto bloqueando ejecución
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc - 30, (gw.now_utc - 30) * 1000, 3705.2, 3705.3)
    res_stale = eng2.run_once(now_utc=gw.now_utc)
    state_row = eng2.db.query_one("SELECT feed_health_json FROM engine_state WHERE id=1")
    assert "obsoleta" in state_row["feed_health_json"]

    # Restaurar tick fresco, abrir manualmente una posición vía execution para probar reconciliación tras reinicio
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3705.2, 3705.3)
    srv_ts = int(utc_to_mt5_server_dt(datetime.fromtimestamp(gw.now_utc, tz=UTC)).timestamp())
    gw.positions.append(
        SimpleNamespace(
            ticket=777,
            identifier=777,
            symbol="XAUUSD",
            magic=26120102,
            type=0,
            volume=0.04,
            price_open=3705.3,
            price_current=3715.3,
            sl=3698.49,
            tp=3749.99,
            profit=40.0,
            swap=0.0,
            time=srv_ts,
            comment="NL:GOLD_LIQUIDITY",
        )
    )
    gw.deals.append(
        SimpleNamespace(
            ticket=8001, order=777, position_id=777, symbol="XAUUSD", magic=26120102,
            entry=0, type=0, volume=0.04, price=3705.3, profit=0.0, commission=-0.15, swap=0.0, fee=0.0, time=srv_ts, comment="", reason=0
        )
    )

    # Reiniciar motor: debe recuperar la posición 777 y actualizar MFE
    eng3 = NanoLiquidityEngine(cfg_path, gw=gw, demo_orders_authorized=True)
    eng3.startup(now_utc=gw.now_utc + 10)
    _seed_calendar_ok(eng3, gw.now_utc + 10)
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc + 10, (gw.now_utc + 10) * 1000, 3715.3, 3715.4)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc + 10, (gw.now_utc + 10) * 1000, 27074.5, 27075.0)
    eng3.run_once(now_utc=gw.now_utc + 10)
    pos_row = eng3.db.query_one("SELECT * FROM positions WHERE position_id=777")
    assert pos_row is not None and pos_row["status"] == "OPEN"
    assert pos_row["mfe_usd"] > 0

    # Cerrar en MT5 por TP y reconciliar
    gw.positions.clear()
    close_srv_ts = int(utc_to_mt5_server_dt(datetime.fromtimestamp(gw.now_utc + 120, tz=UTC)).timestamp())
    gw.deals.append(
        SimpleNamespace(
            ticket=8002, order=778, position_id=777, symbol="XAUUSD", magic=26120102,
            entry=1, type=1, volume=0.04, price=3749.99, profit=178.76, commission=-0.15, swap=0.0, fee=0.0, time=close_srv_ts, comment="[tp 3749.99]", reason=5
        )
    )
    eng3.run_once(now_utc=gw.now_utc + 125)
    pos_closed = eng3.db.query_one("SELECT * FROM positions WHERE position_id=777")
    assert pos_closed["status"] == "CLOSED"
    assert pos_closed["close_reason"] == "TP"
    assert pos_closed["net_pnl"] == 178.46
    eng3.shutdown()


def test_engine_e2e_three_positions_live_demo_orders(temp_env):
    """Verifica ejecución E2E en DEMO_ORDERS de V1, V2 y V3 hasta el tope de 3 posiciones / USD 75."""
    _, cfg_path, cfg, gw = temp_env
    t_now = int(datetime(2026, 12, 4, 10, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    prev_day = int(datetime(2026, 12, 2, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())

    # XAUUSD H1 ALCISTA (>= 20 velas cerradas)
    h1_t0 = (t_now - 3600) - 22 * 3600
    h1_seq = [(3700, 3702, 3698, 3700)] * 8 + [
        (3700, 3702, 3698, 3701), (3701, 3702, 3696, 3697), (3697, 3698, 3690, 3692),  # SL1=3690
        (3692, 3700, 3691, 3699), (3699, 3704, 3698, 3703), (3703, 3710, 3702, 3708),  # SH1=3710
        (3708, 3709, 3704, 3705), (3705, 3706, 3700, 3701), (3701, 3702, 3695, 3696),  # SL2=3695
        (3696, 3705, 3696, 3704), (3704, 3712, 3703, 3711), (3711, 3720, 3710, 3718),  # SH2=3720
        (3718, 3718, 3712, 3714), (3714, 3715, 3710, 3712),
    ]
    h1_bars = [make_bar("XAUUSD", "H1", h1_t0 + i * 3600, *p) for i, p in enumerate(h1_seq)]

    m5_xau = []
    t = prev_day
    while t < t_now - 9 * 300:
        m5_xau.append(make_bar("XAUUSD", "M5", t, 3720.0, 3750.0, 3700.0, 3715.0))
        t += 300
    for i, p in enumerate([
        (3702.0, 3703.0, 3701.0, 3702.5), (3702.5, 3704.0, 3702.0, 3703.5), (3703.5, 3704.8, 3703.0, 3704.0),
        (3704.0, 3704.5, 3701.5, 3702.0), (3702.0, 3703.0, 3700.5, 3701.0), (3701.0, 3702.0, 3700.2, 3700.5),
    ]):
        m5_xau.append(make_bar("XAUUSD", "M5", t_now - (9 - i) * 300, *p))
    m1_xau = [make_bar("XAUUSD", "M1", (t_now - 3 * 300) - (40 - i) * 60, 3701.0, 3702.0, 3700.5, 3701.2) for i in range(40)]

    # NAS100: OR completo 09:30-09:45 (27050..27100), PDH=27250 intacto (sin ser tocado en sesiones de hoy)
    or_start = int(datetime(2026, 12, 4, 9, 30, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    prev_day_end = int(datetime(2026, 12, 3, 17, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    m5_nas = []
    t = prev_day
    while t < or_start:
        hi_v = 27250.0 if t < prev_day_end else 27180.0
        m5_nas.append(make_bar("NAS100", "M5", t, 27080.0, hi_v, 26900.0, 27075.0))
        t += 300
    m5_nas.extend([
        make_bar("NAS100", "M5", or_start, 27075.0, 27100.0, 27050.0, 27080.0),
        make_bar("NAS100", "M5", or_start + 300, 27080.0, 27095.0, 27060.0, 27085.0),
        make_bar("NAS100", "M5", or_start + 600, 27085.0, 27098.0, 27055.0, 27090.0),
    ])
    m1_nas = [make_bar("NAS100", "M1", or_start - (30 - i) * 60, 27070.0, 27085.0, 27065.0, 27075.0) for i in range(30)]
    for i in range(15):
        hi = 27100.0 if i == 5 else 27095.0
        lo = 27050.0 if i == 10 else 27055.0
        m1_nas.append(make_bar("NAS100", "M1", or_start + i * 60, 27075.0, hi, lo, 27080.0))

    gw.bars[("XAUUSD", "H1")] = h1_bars
    gw.bars[("XAUUSD", "M15")] = [make_bar("XAUUSD", "M15", t_now - (20 - i) * 900, 3710.0, 3720.0, 3705.0, 3712.0) for i in range(20)]
    gw.bars[("XAUUSD", "M5")] = m5_xau
    gw.bars[("XAUUSD", "M1")] = m1_xau
    gw.bars[("NAS100", "H1")] = [make_bar("NAS100", "H1", (t_now - 3600) - (25 - i) * 3600, 27060.0, 27090.0, 27050.0, 27075.0) for i in range(25)]
    gw.bars[("NAS100", "M15")] = [make_bar("NAS100", "M15", t_now - (20 - i) * 900, 27060.0, 27080.0, 27050.0, 27070.0) for i in range(20)]
    gw.bars[("NAS100", "M5")] = m5_nas
    gw.bars[("NAS100", "M1")] = m1_nas

    from nanoliquidity.models import QuoteTick
    gw.now_utc = or_start + 15 * 60
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3700.4, 3700.5)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27079.5, 27080.0)

    eng = NanoLiquidityEngine(cfg_path, gw=gw, demo_orders_authorized=True)
    eng.startup(now_utc=gw.now_utc)
    _seed_calendar_ok(eng, gw.now_utc)
    eng.run_once(now_utc=gw.now_utc)

    # Vela M5 09:45-09:50: XAU barre PDL+reclaim, NAS rompe ORH (27110 > 27100)
    b_x_sw = make_bar("XAUUSD", "M5", or_start + 15 * 60, 3700.5, 3701.0, 3698.5, 3700.8)
    b_n_bo = make_bar("NAS100", "M5", or_start + 15 * 60, 27090.0, 27112.0, 27088.0, 27110.0)
    m5_xau.append(b_x_sw)
    m5_nas.append(b_n_bo)
    for k in range(5):
        m1_xau.append(make_bar("XAUUSD", "M1", b_x_sw.open_time + k * 60, 3700.2, 3701.0, 3699.5, 3700.6))
        m1_nas.append(make_bar("NAS100", "M1", b_n_bo.open_time + k * 60, 27095.0, 27112.0, 27090.0, 27110.0))
    gw.now_utc = b_x_sw.close_time
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3700.7, 3700.8)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27109.5, 27110.0)
    eng.run_once(now_utc=gw.now_utc)

    # Vela M5 09:50-09:55: XAU desarrolla pivote M1 (2+2 en 3702.5) tras reclaim y NAS inicia pullback al rango
    m5_xau.append(make_bar("XAUUSD", "M5", b_x_sw.close_time, 3700.8, 3702.6, 3700.5, 3701.7))
    m5_nas.append(make_bar("NAS100", "M5", b_x_sw.close_time, 27108.0, 27111.0, 27104.0, 27106.0))
    for k, px in enumerate([
        (3700.8, 3701.4, 3700.6, 3701.2),
        (3701.2, 3701.9, 3701.0, 3701.7),
        (3701.7, 3702.5, 3701.5, 3702.0),
        (3702.0, 3702.2, 3701.2, 3701.4),
        (3701.4, 3701.9, 3701.1, 3701.7),
    ]):
        m1_xau.append(make_bar("XAUUSD", "M1", b_x_sw.close_time + k * 60, *px))
        m1_nas.append(make_bar("NAS100", "M1", b_x_sw.close_time + k * 60, 27108.0, 27111.0, 27104.0, 27106.0))
    gw.now_utc = b_x_sw.close_time + 300
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3701.6, 3701.7)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27104.5, 27105.0)
    eng.run_once(now_utc=gw.now_utc)

    # Gatillo M1 en XAU (dispara V1 y V2) y en NAS (dispara V3) -> 3 posiciones simultáneas abiertas!
    m1_x_trig = make_bar("XAUUSD", "M1", b_x_sw.close_time + 300, 3701.7, 3703.4, 3701.6, 3703.2)
    m1_n_trig = make_bar("NAS100", "M1", b_x_sw.close_time + 300, 27100.5, 27104.0, 27098.0, 27103.5)
    m1_xau.append(m1_x_trig)
    m1_nas.append(m1_n_trig)
    gw.now_utc = m1_x_trig.close_time
    gw.ticks["XAUUSD"] = QuoteTick("XAUUSD", gw.now_utc, gw.now_utc * 1000, 3703.1, 3703.2)
    gw.ticks["NAS100"] = QuoteTick("NAS100", gw.now_utc, gw.now_utc * 1000, 27103.4, 27103.5)
    res = eng.run_once(now_utc=gw.now_utc)

    assert len(gw.positions) == 3
    magics = {p.magic for p in gw.positions}
    assert magics == {26120101, 26120102, 26120103}
    assert res["budget"].open_positions_total == 3
    assert res["budget"].correlated_gold_exposure_usd <= 50.0
    eng.shutdown()
