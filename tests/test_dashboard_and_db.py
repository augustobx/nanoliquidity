"""Pruebas obligatorias de persistencia, historial, dashboard FastAPI, autenticación y exportaciones."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from nanoliquidity.accounting import AccountingService
from nanoliquidity.dashboard_api import create_app
from nanoliquidity.db import Database
from nanoliquidity.time_utils import TZ_ARG, TZ_NY, UTC
from tests.conftest import make_bar


def test_history_yesterday_custom_overnight_metrics_and_exports(temp_env):
    _, cfg_path, cfg, gw = temp_env
    db = Database(cfg["db_path"])
    acc = AccountingService(db)

    now_dt = datetime(2026, 12, 6, 14, 0, tzinfo=TZ_ARG)
    now_u = int(now_dt.astimezone(UTC).timestamp())
    yest_open = int((now_dt - timedelta(days=2)).astimezone(UTC).timestamp())
    yest_close = int((now_dt - timedelta(days=1)).astimezone(UTC).timestamp())
    today_close = int((now_dt - timedelta(hours=2)).astimezone(UTC).timestamp())

    with db.transaction(immediate=True) as conn:
        # Operación entre dos jornadas (abierta anteayer, cerrada ayer) -> +100 USD
        conn.execute(
            """
            INSERT INTO positions(position_id, ticket, modality, magic, symbol, direction, volume, open_time_utc, close_time_utc, requested_entry, entry_price, exit_price, sl_initial, tp_initial, sl_current, tp_current, expected_rr, fill_rr, risk_usd, commission_total, swap_total, fee_total, gross_pnl, net_pnl, status, close_reason, duration_seconds, updated_utc)
            VALUES (101, 101, 'GOLD_LIQUIDITY_TREND', 26120101, 'XAUUSD', 'BUY', 0.04, ?, ?, 3700, 3700, 3726, 3693.8, 3726, 3693.8, 3726, 4.1, 4.1, 25.0, -0.30, -1.20, 0.0, 101.5, 100.0, 'CLOSED', 'TP', 86400, '2026-12-05T14:00:00Z'),
                   (102, 102, 'NASDAQ_OPENING_RANGE', 26120103, 'NAS100', 'SELL', 0.2, ?, ?, 27000, 27000, 27125, 27125, 26500, 27125, 26500, 4.0, 4.0, 25.0, 0.0, 0.0, 0.0, -25.0, -25.0, 'CLOSED', 'SL', 3600, '2026-12-06T12:00:00Z')
            """,
            (yest_open, yest_close, yest_close, today_close),
        )
        # Usuario para verificar que el ZIP nunca incluye credenciales
        conn.execute(
            "INSERT INTO auth_users VALUES('operador', 'pbkdf2_sha256$200000$00$secret', 'OWNER', '2026-12-06T00:00:00Z', '2026-12-06T00:00:00Z')"
        )

    rep_yest = acc.get_history_report("yesterday", now_utc=now_u)
    assert rep_yest["summary"]["closed_count"] == 1
    assert rep_yest["summary"]["net_positions_usd"] == 100.0
    assert rep_yest["summary"]["win_rate_pct"] == 100.0
    assert rep_yest["summary"]["profit_factor"] is None  # sin pérdidas -> no fabrica PF ficticio!

    yest_str = (now_dt.date() - timedelta(days=1)).isoformat()
    today_str = now_dt.date().isoformat()
    rep_all = acc.get_history_report("custom", yest_str, today_str, now_utc=now_u)
    assert rep_all["summary"]["closed_count"] == 2
    assert rep_all["summary"]["net_positions_usd"] == 75.0
    assert rep_all["summary"]["profit_factor"] == 4.0
    assert rep_all["summary"]["cumulative_r"] == 3.0

    # Dashboard FastAPI + Auth + Configuración + Exportaciones + Motor detenido
    # Cargar barras de ejemplo en FakeMT5 para probar /api/charts/data
    gw.bars[("XAUUSD", "M5")] = [make_bar("XAUUSD", "M5", now_u - 600, 3700, 3705, 3699, 3704)]
    app = create_app(cfg_path, gw_factory=lambda: gw)
    client = TestClient(app)

    # Sin login -> 401
    assert client.get("/api/overview").status_code == 401

    # Setup falla porque ya existe operador, login funciona
    r_login = client.post("/api/auth/login", json={"username": "operador", "password": "wrong"})
    assert r_login.status_code == 401

    # Configurar usuario real vía hash helper
    from nanoliquidity.dashboard_api import hash_password
    with db.transaction(immediate=True) as conn:
        conn.execute("UPDATE auth_users SET password_hash=? WHERE username='operador'", (hash_password("NanoPass2026!"),))

    r_ok = client.post("/api/auth/login", json={"username": "operador", "password": "NanoPass2026!"})
    assert r_ok.status_code == 200
    csrf = r_ok.json()["csrf_token"]

    # Motor detenido nunca se muestra activo
    ov = client.get("/api/overview").json()
    assert ov["engine"]["status"] == "DETENIDO"
    assert ov["engine"]["alive"] is False

    # Pausa sin CSRF rechazada, con CSRF aceptada
    assert client.post("/api/engine/pause", json={}).status_code == 403
    assert client.post("/api/engine/pause", json={}, headers={"X-NL-CSRF": csrf}).status_code == 200
    assert client.get("/api/overview").json()["engine"]["pause_new_entries"] is True

    # Validación de configuración (rechaza RR < 4 o riesgo > exposición, acepta válido y registra historial)
    r_bad_cfg = client.post("/api/config", json={"risk": {"min_net_rr": 2.0}}, headers={"X-NL-CSRF": csrf})
    assert r_bad_cfg.status_code == 400
    r_good_cfg = client.post("/api/config", json={"risk": {"daily_target_usd": 120.0}}, headers={"X-NL-CSRF": csrf})
    assert r_good_cfg.status_code == 200
    assert len(client.get("/api/config").json()["history"]) == 1

    # Gráficos (incluyendo respuesta de estado de mercado cerrado/abierto)
    ch = client.get("/api/charts/data?symbol=XAUUSD&timeframe=M5").json()
    assert len(ch["bars"]) == 1
    assert "market_closed" in ch and "market_status_message" in ch
    # Verificar que index.html referencia la librería real existente en /static/vendor/lightweight-charts.js
    idx_html = client.get("/").text
    assert "/static/vendor/lightweight-charts.js" in idx_html
    assert client.get("/static/vendor/lightweight-charts.js").status_code == 200

    # WebSocket /ws/live con sesión autenticada
    with client.websocket_connect("/ws/live") as ws:
        msg = ws.receive_json()
        assert "engine" in msg and "nanoliquidity_summary" in msg
        assert msg["engine"]["status"] == "DETENIDO"

    # Exportación ZIP sin credenciales ni hashes
    z_resp = client.get("/api/export/diagnostic.zip?preset=all")
    assert z_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(z_resp.content)) as zf:
        names = set(zf.namelist())
        assert "operaciones.csv" in names and "informe_auditoria.json" in names
        joined = "".join(zf.read(n).decode("utf-8", errors="ignore") for n in names)
        assert "pbkdf2_sha256" not in joined
        assert "NanoPass2026!" not in joined

    # Backtesting API: cobertura, validación, ejecución síncrona, detalle, chart replay y exportación
    cov_res = client.get("/api/backtest/coverage")
    assert cov_res.status_code == 200
    assert "coverage" in cov_res.json() and "code_manifest" in cov_res.json()

    # Sin CSRF -> 403
    assert client.post("/api/backtest/runs/start", json={"period_preset": "max_m1"}).status_code == 403

    # Sin historial -> error 400 honesto (sin inventar datos)
    r_empty = client.post("/api/backtest/runs/start", json={"period_preset": "max_m1"}, headers={"X-NL-CSRF": csrf})
    assert r_empty.status_code == 400

    # Poblar warehouse mínimo y lanzar backtest vía API
    from nanoliquidity.history_downloader import HistoryWarehouse
    from tests.conftest import default_nas_spec, default_xau_spec
    from tests.test_backtest_and_parity import _build_multi_day_gold_scenario, _write_bars_to_warehouse, _write_calendar_to_warehouse, _write_ticks_to_warehouse

    wh = HistoryWarehouse(cfg_path.parent / "data" / "history")
    wh.save_spec_snapshot("XAUUSD", default_xau_spec(), {"commission_round_trip_per_lot": 7.34, "slippage_buffer_ticks": 1})
    wh.save_spec_snapshot("NAS100", default_nas_spec(), {"commission_round_trip_per_lot": 0.0, "slippage_buffer_ticks": 2})
    start_active = int(datetime(2026, 12, 7, 0, 0, tzinfo=TZ_NY).astimezone(UTC).timestamp())
    _, _, _, _, bars, ticks_xau = _build_multi_day_gold_scenario(start_active)
    for (sym, tf), arr in bars.items():
        _write_bars_to_warehouse(wh, sym, tf, arr)
    _write_ticks_to_warehouse(wh, "XAUUSD", ticks_xau)
    _write_calendar_to_warehouse(wh, [{"event_id": "c1", "title": "USD CPI", "currency": "USD", "impact": "High", "event_utc": start_active + 1800, "block_start_utc": start_active + 900, "block_end_utc": start_active + 2700, "source": "TEST", "forecast": "3.0", "previous": "3.0"}])

    # Rechazar RR < 4
    r_bad_bt = client.post(
        "/api/backtest/runs/start",
        json={"period_preset": "custom", "from_date": "2026-12-07", "to_date": "2026-12-08", "min_rr": 2.5},
        headers={"X-NL-CSRF": csrf},
    )
    assert r_bad_bt.status_code == 400

    r_ok_bt = client.post(
        "/api/backtest/runs/start",
        json={
            "period_preset": "custom",
            "from_date": "2026-12-07",
            "to_date": "2026-12-08",
            "warmup_days": 3,
            "modalities": ["GOLD_LIQUIDITY_TREND", "GOLD_LIQUIDITY_FREE"],
            "sync": True,
        },
        headers={"X-NL-CSRF": csrf},
    )
    assert r_ok_bt.status_code == 200
    rid = r_ok_bt.json()["run_id"]
    assert r_ok_bt.json()["status"] == "COMPLETED"

    det = client.get(f"/api/backtest/runs/{rid}").json()
    assert det["summary"]["closed_count"] >= 1
    pid = det["trades"][0]["position_id"]
    tr_ch = client.get(f"/api/backtest/runs/{rid}/chart/{pid}?timeframe=M5").json()
    assert tr_ch["selected_trade"]["position_id"] == pid and len(tr_ch["bars"]) > 0
    assert "annotation_audit" in tr_ch and "selected_setup" in tr_ch

    # Exportación de imágenes PNG M15 y M1 + ZIP de auditoría visual sin re-ejecutar backtest
    r_png15 = client.get(f"/api/backtest/runs/{rid}/trade-image/{pid}?tf=M15")
    r_png1 = client.get(f"/api/backtest/runs/{rid}/trade-image/{pid}?tf=M1")
    assert r_png15.status_code == 200 and r_png15.content[:8] == b"\x89PNG\r\n\x1a\n" and len(r_png15.content) > 15000
    assert r_png1.status_code == 200 and r_png1.content[:8] == b"\x89PNG\r\n\x1a\n" and len(r_png1.content) > 15000

    r_vzip = client.get(f"/api/backtest/runs/{rid}/export/visual-audit.zip")
    assert r_vzip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_vzip.content)) as vz:
        vnames = set(vz.namelist())
        mod_name = det["trades"][0]["modality"]
        assert f"{mod_name}/op_{pid}/op_{pid}_M15.png" in vnames
        assert f"{mod_name}/op_{pid}/op_{pid}_M1.png" in vnames
        assert {"operaciones.csv", "senales_y_decisiones.json", "resumen_estadistico.json", "configuracion.json"}.issubset(vnames)

    assert client.get(f"/api/backtest/runs/{rid}/export/trades").status_code == 200
    assert client.get(f"/api/backtest/runs/{rid}/export/json").status_code == 200
    assert client.post(f"/api/backtest/runs/{rid}/pause", json={}).status_code == 403
