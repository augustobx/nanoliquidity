"""Backend FastAPI, WebSocket en tiempo real y autenticación local segura para el dashboard."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import threading
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .accounting import AccountingService
from .backtest import (
    BacktestRunConfig,
    BacktestRunner,
    BacktestStore,
    _resolve_run_files,
    audit_run_recovery,
    export_backtest_data,
    get_backtest_setup_chart,
    get_backtest_trade_chart,
    get_run_error_diagnostic,
    load_backtest_report,
)
from .calendar_service import EconomicCalendarService
from .chart_export import build_visual_audit_zip, render_trade_png
from .config import apply_config_patch, config_public_view, load_config, save_config_atomic, utc_iso_now
from .db import Database
from .execution import ExecutionManager, NANOLIQUIDITY_MAGICS
from .exports import ExportService
from .history_downloader import HistoricalDownloader, HistoryWarehouse
from .liquidity import compute_sessions_and_liquidity, detect_pivots
from .models import CloseReason, ENGINE_VERSION, ModalityId
from .mt5_gateway import MT5Gateway, RealMT5Gateway
from .parity import compute_code_manifest
from .risk import RiskBudgetManager
from .smc_core import analyze_smc_structure, build_causal_h4_bars, compute_dealing_range, detect_fvgs_in_bars, update_zone_lifecycle
from .strategy_orb import NasdaqORBEngine
from .time_utils import TIMEFRAME_SECONDS, TZ_ARG, UTC, arg_date_bounds


ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "static"


def hash_password(password: str, salt_hex: str | None = None) -> str:
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"pbkdf2_sha256$200000${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        alg, iter_s, salt_hex, hash_hex = stored.split("$", 3)
        if alg != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iter_s))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


class SetupAuthBody(BaseModel):
    username: str
    password: str


class LoginBody(BaseModel):
    username: str
    password: str


class ConfirmActionBody(BaseModel):
    confirm_text: str


class ClosePositionBody(BaseModel):
    position_id: int
    confirm_text: str


class HistoryDownloadBody(BaseModel):
    include_ticks: bool = True
    include_calendar: bool = True


class BacktestStartBody(BaseModel):
    period_preset: str = "max_high_fidelity"  # max_high_fidelity | max_m1 | custom
    from_date: str = ""
    to_date: str = ""
    warmup_days: int = 14
    modalities: list[str] = [
        ModalityId.GOLD_LIQUIDITY_TREND.value,
        ModalityId.GOLD_LIQUIDITY_FREE.value,
        ModalityId.NASDAQ_OPENING_RANGE.value,
    ]
    initial_capital_usd: float = 10000.0
    risk_per_trade_usd: float = 25.0
    daily_budget_usd: float = 100.0
    daily_target_usd: float = 100.0
    min_rr: float = 4.0
    latency_ms: int = 0
    extra_slippage_ticks: int = 0
    use_ticks_if_available: bool = True
    apply_news_filter: bool = True
    note: str = ""
    sync: bool = False


def create_app(
    cfg_path: str | Path | None = None,
    gw_factory: Any = None,
) -> FastAPI:
    cfg_file = Path(cfg_path or (ROOT_DIR / "config.json"))
    cfg = load_config(cfg_file)
    db_path = Path(cfg["db_path"])
    if not db_path.is_absolute():
        db_path = cfg_file.parent / db_path
    db = Database(db_path)

    def get_cfg() -> dict[str, Any]:
        return load_config(cfg_file)

    accounting = AccountingService(db)
    exports = ExportService(db, get_cfg)

    app = FastAPI(title="NanoLiquidity V1.3.2 Dashboard", docs_url=None, redoc_url=None)
    app.state.cfg_file = cfg_file
    app.state.db = db
    app.state.gw_factory = gw_factory

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_headers_and_host_guard(request: Request, call_next: Any) -> Response:
        host = (request.headers.get("host") or "").split(":")[0].lower()
        if host not in ("127.0.0.1", "localhost", "testserver", ""):
            return JSONResponse({"error": "Host no autorizado (solo localhost)"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:; "
            "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; "
            "frame-ancestors 'none'"
        )
        return response

    def _get_session(session_id: str | None) -> dict[str, Any] | None:
        if not session_id:
            return None
        row = db.query_one("SELECT * FROM auth_sessions WHERE session_id = ?", (session_id,))
        if row is None:
            return None
        exp = datetime.fromisoformat(row["expires_utc"])
        if datetime.now(tz=UTC) >= exp:
            with db.transaction(immediate=True) as conn:
                conn.execute("DELETE FROM auth_sessions WHERE session_id = ?", (session_id,))
            return None
        return row

    def require_auth(
        nl_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        sess = _get_session(nl_session)
        if sess is None:
            raise HTTPException(status_code=401, detail="Sesión expirada o no iniciada. Inicie sesión nuevamente.")
        return sess

    def require_csrf(
        request: Request,
        sess: dict[str, Any] = Depends(require_auth),
        x_nl_csrf: str | None = Header(default=None),
    ) -> dict[str, Any]:
        origin = request.headers.get("origin")
        if origin and not (origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost")):
            raise HTTPException(status_code=403, detail="Origen no autorizado")
        if not x_nl_csrf or not secrets.compare_digest(x_nl_csrf, str(sess["csrf_token"])):
            raise HTTPException(status_code=403, detail="Token CSRF inválido o desactualizado. Recargue la página o vuelva a iniciar sesión.")
        return sess

    def _create_session(username: str) -> tuple[str, str]:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        now = datetime.now(tz=UTC)
        exp = now + timedelta(hours=12)
        with db.transaction(immediate=True) as conn:
            conn.execute("DELETE FROM auth_sessions WHERE expires_utc <= ?", (now.isoformat(),))
            conn.execute(
                "INSERT INTO auth_sessions(session_id, username, csrf_token, created_utc, expires_utc) VALUES(?, ?, ?, ?, ?)",
                (sid, username, csrf, now.isoformat(), exp.isoformat()),
            )
        return sid, csrf

    @app.get("/", response_class=HTMLResponse)
    def serve_index() -> Response:
        idx = STATIC_DIR / "index.html"
        if not idx.exists():
            return HTMLResponse("<h1>NanoLiquidity Dashboard</h1><p>Falta static/index.html</p>", status_code=500)
        return FileResponse(idx)

    @app.get("/api/auth/status")
    def auth_status(nl_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        users = db.query_one("SELECT COUNT(*) AS cnt FROM auth_users")
        needs_setup = (int(users["cnt"]) if users else 0) == 0
        sess = _get_session(nl_session)
        if sess is None:
            return {"authenticated": False, "needs_setup": needs_setup, "username": None, "csrf_token": None}
        return {
            "authenticated": True,
            "needs_setup": False,
            "username": sess["username"],
            "csrf_token": sess["csrf_token"],
        }

    @app.post("/api/auth/setup")
    def auth_setup(body: SetupAuthBody) -> JSONResponse:
        users = db.query_one("SELECT COUNT(*) AS cnt FROM auth_users")
        if users and int(users["cnt"]) > 0:
            raise HTTPException(status_code=400, detail="El acceso inicial ya fue configurado.")
        uname = body.username.strip()
        if len(uname) < 3 or len(body.password) < 8:
            raise HTTPException(status_code=400, detail="Usuario mínimo 3 caracteres y contraseña mínima 8 caracteres.")
        now = utc_iso_now()
        with db.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO auth_users(username, password_hash, role, created_utc, updated_utc) VALUES(?, ?, 'OWNER', ?, ?)",
                (uname, hash_password(body.password), now, now),
            )
        db.log_audit("INFO", "AUTH_SETUP", f"Credencial inicial de operador creada para {uname}")
        sid, csrf = _create_session(uname)
        resp = JSONResponse({"authenticated": True, "username": uname, "csrf_token": csrf})
        resp.set_cookie("nl_session", sid, httponly=True, samesite="strict", path="/")
        return resp

    @app.post("/api/auth/login")
    def auth_login(body: LoginBody) -> JSONResponse:
        user = db.query_one("SELECT * FROM auth_users WHERE username = ?", (body.username.strip(),))
        if user is None or not verify_password(body.password, str(user["password_hash"])):
            raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos.")
        sid, csrf = _create_session(str(user["username"]))
        db.log_audit("INFO", "AUTH_LOGIN", f"Sesión de dashboard iniciada por {user['username']}")
        resp = JSONResponse({"authenticated": True, "username": user["username"], "csrf_token": csrf})
        resp.set_cookie("nl_session", sid, httponly=True, samesite="strict", path="/")
        return resp

    @app.post("/api/auth/logout")
    def auth_logout(nl_session: str | None = Cookie(default=None)) -> JSONResponse:
        if nl_session:
            with db.transaction(immediate=True) as conn:
                conn.execute("DELETE FROM auth_sessions WHERE session_id = ?", (nl_session,))
        resp = JSONResponse({"authenticated": False})
        resp.delete_cookie("nl_session", path="/")
        return resp

    def build_live_payload() -> dict[str, Any]:
        c = get_cfg()
        now_ts = int(datetime.now(tz=UTC).timestamp())
        state = db.query_one("SELECT * FROM engine_state WHERE id=1") or {}
        hb = state.get("heartbeat_utc")
        engine_alive = False
        if hb:
            try:
                hb_ts = datetime.fromisoformat(str(hb)).astimezone(UTC).timestamp()
                engine_alive = (datetime.now(tz=UTC).timestamp() - hb_ts) <= 15.0 and state.get("status") != "DETENIDO"
            except Exception:
                engine_alive = False
        reported_status = str(state.get("status") or "DETENIDO")
        if not engine_alive and reported_status == "ACTIVO":
            reported_status = "DETENIDO"

        budget_mgr = RiskBudgetManager(db, c)
        budget = budget_mgr.get_budget_snapshot(now_ts)
        cal_svc = EconomicCalendarService(db, c)
        news_eval = cal_svc.evaluate_block(now_ts)

        open_positions = db.query_all("SELECT * FROM positions WHERE status='OPEN' ORDER BY open_time_utc DESC")
        all_closed = db.query_all("SELECT net_pnl FROM positions WHERE status='CLOSED'")
        cum_net = round(sum(float(r["net_pnl"]) for r in all_closed), 2)
        floating_total = round(sum(float(p["net_pnl"]) for p in open_positions), 2)

        today_rep = accounting.get_history_report("today", now_utc=now_ts)
        daily_realized = float(today_rep["summary"]["net_positions_usd"])

        # Duración en vivo para posiciones abiertas
        for p in open_positions:
            p["duration_live_seconds"] = max(0, now_ts - int(p["open_time_utc"]))
            p["open_time_arg"] = datetime.fromtimestamp(int(p["open_time_utc"]), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART")

        return {
            "engine_version": ENGINE_VERSION,
            "server_time_utc": datetime.now(tz=UTC).isoformat(),
            "server_time_arg": datetime.now(tz=TZ_ARG).strftime("%Y-%m-%d %H:%M:%S ART"),
            "engine": {
                "status": reported_status,
                "alive": engine_alive,
                "operational_mode": c["operational_mode"],
                "pause_new_entries": bool(state.get("pause_new_entries")),
                "lock_reason": state.get("lock_reason") or "",
                "heartbeat_utc": hb,
                "account_key": state.get("account_key") or "",
                "account_mode": state.get("account_mode") or "",
                "margin_mode": state.get("margin_mode") or 0,
                "equity": float(state.get("equity") or 0.0),
                "balance": float(state.get("balance") or 0.0),
                "free_margin": float(state.get("free_margin") or 0.0),
            },
            "nanoliquidity_summary": {
                "daily_realized_usd": round(daily_realized, 2),
                "daily_floating_usd": floating_total,
                "cumulative_realized_usd": cum_net,
                "daily_target_usd": float(c["risk"]["daily_target_usd"]),
                "budget_daily_usd": budget.daily_budget_usd,
                "budget_used_usd": budget.budget_used_usd,
                "budget_remaining_usd": budget.budget_remaining_usd,
                "open_exposure_usd": budget.open_reserved_risk_usd,
                "correlated_gold_exposure_usd": budget.correlated_gold_exposure_usd,
                "open_positions_count": budget.open_positions_total,
            },
            "feeds": json.loads(state.get("feed_health_json") or "{}"),
            "modalities": json.loads(state.get("modality_states_json") or "{}"),
            "open_positions": open_positions,
            "news": {
                "blocked": news_eval.blocked,
                "reason": news_eval.reason,
                "health": news_eval.health.__dict__,
                "upcoming": news_eval.upcoming_events[:10],
            },
            "config_public": config_public_view(c),
        }

    @app.get("/api/overview")
    def api_overview(_sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        return build_live_payload()

    @app.websocket("/ws/live")
    async def ws_live(websocket: WebSocket) -> None:
        session_id = websocket.cookies.get("nl_session")
        if _get_session(session_id) is None:
            await websocket.close(code=4401)
            return
        await websocket.accept()
        try:
            while True:
                await websocket.send_json(build_live_payload())
                await asyncio.sleep(1.0)
        except WebSocketDisconnect:
            return
        except Exception:
            return

    @app.get("/api/positions/open")
    def api_open_positions(_sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        return {"positions": build_live_payload()["open_positions"]}

    @app.get("/api/orders")
    def api_orders(
        state: str = "",
        limit: int = 100,
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        sql = "SELECT * FROM orders"
        params: list[Any] = []
        if state:
            sql += " WHERE state = ?"
            params.append(state)
        sql += " ORDER BY rowid DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        return {"orders": db.query_all(sql, tuple(params))}

    def _with_mt5(fn: Any) -> Any:
        gw: MT5Gateway = app.state.gw_factory() if app.state.gw_factory else RealMT5Gateway()
        if not gw.initialize():
            raise HTTPException(status_code=503, detail=f"Terminal MT5 no disponible: {gw.last_error()}")
        try:
            return fn(gw)
        finally:
            gw.shutdown()

    @app.post("/api/positions/close")
    def api_close_position(
        body: ClosePositionBody,
        sess: dict[str, Any] = Depends(require_csrf),
    ) -> dict[str, Any]:
        if body.confirm_text.strip().upper() != "CERRAR":
            raise HTTPException(status_code=400, detail="Debe escribir CERRAR para confirmar el cierre manual.")
        pos = db.query_one("SELECT * FROM positions WHERE position_id = ?", (body.position_id,))
        if pos is None or int(pos["magic"]) not in NANOLIQUIDITY_MAGICS:
            raise HTTPException(status_code=404, detail="Posición no encontrada o no pertenece a NanoLiquidity.")

        c = get_cfg()
        now_ts = int(datetime.now(tz=UTC).timestamp())

        def _do_close(gw: MT5Gateway) -> tuple[bool, str]:
            acct = gw.validate_account(str(c["broker"]), True, True, True, True)
            if not acct.ok:
                raise HTTPException(status_code=400, detail=acct.reason)
            mgr = ExecutionManager(gw, db, c, RiskBudgetManager(db, c))
            return mgr.close_position_verified(body.position_id, CloseReason.MANUAL_CLOSE, now_ts)

        ok, msg = _with_mt5(_do_close)
        db.log_audit("WARN", "MANUAL_CLOSE", f"Cierre manual solicitado por {sess['username']} para pos={body.position_id}: {msg}", modality=str(pos["modality"]), symbol=str(pos["symbol"]))
        if not ok:
            raise HTTPException(status_code=500, detail=msg)
        return {"ok": True, "message": msg}

    @app.post("/api/positions/close-all")
    def api_close_all(
        body: ConfirmActionBody,
        sess: dict[str, Any] = Depends(require_csrf),
    ) -> dict[str, Any]:
        if body.confirm_text.strip().upper() != "CERRAR TODAS":
            raise HTTPException(status_code=400, detail="Debe escribir CERRAR TODAS para confirmar.")
        c = get_cfg()
        now_ts = int(datetime.now(tz=UTC).timestamp())

        def _do_close_all(gw: MT5Gateway) -> list[dict[str, Any]]:
            acct = gw.validate_account(str(c["broker"]), True, True, True, True)
            if not acct.ok:
                raise HTTPException(status_code=400, detail=acct.reason)
            mgr = ExecutionManager(gw, db, c, RiskBudgetManager(db, c))
            return mgr.close_all_nanoliquidity_positions(CloseReason.MANUAL_CLOSE, now_ts)

        results = _with_mt5(_do_close_all)
        db.log_audit("CRITICAL", "MANUAL_CLOSE_ALL", f"Cierre total NanoLiquidity solicitado por {sess['username']}", detail={"results": results})
        return {"ok": True, "results": results}

    @app.post("/api/engine/pause")
    def api_pause_entries(sess: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
        with db.transaction(immediate=True) as conn:
            conn.execute("UPDATE engine_state SET pause_new_entries = 1 WHERE id=1")
        db.log_audit("WARN", "ENGINE_PAUSE", f"Nuevas entradas pausadas manualmente por {sess['username']}")
        return {"paused": True}

    @app.post("/api/engine/resume")
    def api_resume_entries(sess: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
        state = db.query_one("SELECT lock_reason FROM engine_state WHERE id=1")
        if state and state.get("lock_reason"):
            raise HTTPException(status_code=400, detail=f"Bloqueo crítico pendiente: {state['lock_reason']}")
        with db.transaction(immediate=True) as conn:
            conn.execute("UPDATE engine_state SET pause_new_entries = 0 WHERE id=1")
        db.log_audit("INFO", "ENGINE_RESUME", f"Nuevas entradas reanudadas por {sess['username']}")
        return {"paused": False}

    @app.get("/api/charts/data")
    def api_chart_data(
        symbol: str = Query("XAUUSD"),
        timeframe: str = Query("M5"),
        modality: str = Query("GOLD_LIQUIDITY_TREND"),
        trade_id: int | None = Query(default=None),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        if symbol not in ("XAUUSD", "NAS100"):
            raise HTTPException(status_code=400, detail="Instrumento no válido")
        if timeframe not in ("M1", "M5", "M15", "H1", "H4"):
            raise HTTPException(status_code=400, detail="Temporalidad no válida")

        c = get_cfg()
        broker_sym = c["symbols"][symbol]["broker_symbol"]
        bars_payload: list[dict[str, Any]] = []
        mt5_error = ""
        market_closed = False
        market_status_message = ""
        data_source = "MT5"
        m5_bars_raw: list[Any] = []
        tick_size_fallback = 0.01 if symbol == "XAUUSD" else 0.1
        now_ts = int(datetime.now(tz=UTC).timestamp())
        max_q_age = float(c["execution"]["max_quote_age_seconds"])

        trade_obj: dict[str, Any] | None = None
        cutoff_utc: int | None = None
        if trade_id is not None:
            trade_obj = db.query_one("SELECT * FROM positions WHERE position_id = ?", (trade_id,))
            if trade_obj is None:
                raise HTTPException(status_code=404, detail="Operación histórica no encontrada")
            symbol = str(trade_obj["symbol"])
            broker_sym = c["symbols"][symbol]["broker_symbol"]
            cutoff_utc = int(trade_obj["open_time_utc"])

        def _fetch_bars(gw: MT5Gateway) -> dict[str, Any]:
            nonlocal m5_bars_raw, tick_size_fallback, market_closed, market_status_message
            spec = gw.ensure_symbol(broker_sym)
            if spec is not None and spec.trade_tick_size > 0:
                tick_size_fallback = spec.trade_tick_size
            quote = gw.get_tick(symbol, broker_sym)
            if trade_obj is not None:
                open_dt = datetime.fromtimestamp(int(trade_obj["open_time_utc"]) - 12 * 3600, tz=UTC)
                end_ts = int(trade_obj["close_time_utc"] or datetime.now(tz=UTC).timestamp()) + 2 * 3600
                end_dt = datetime.fromtimestamp(end_ts, tz=UTC)
                bars = gw.get_bars_range(symbol, broker_sym, timeframe, open_dt, end_dt) or []
            else:
                bars = gw.get_bars(symbol, broker_sym, timeframe, 300) or []
                m5_bars_raw = gw.get_bars(symbol, broker_sym, "M5", 900) or []

            if quote is None or (now_ts - quote.time_utc) > max_q_age or (spec is not None and spec.trade_mode != 4):
                market_closed = True
                market_status_message = (
                    "Mercado cerrado o sin cotización fresca en MT5 — mostrando últimas velas reales disponibles."
                    if bars
                    else "Mercado cerrado y sin velas recibidas desde MT5."
                )
            else:
                market_closed = False
                market_status_message = f"Mercado abierto · Bid {quote.bid} / Ask {quote.ask}"

            seen_t: set[int] = set()
            clean: list[dict[str, Any]] = []
            for b in sorted(bars, key=lambda x: x.open_time):
                ot = int(b.open_time)
                if ot in seen_t:
                    continue
                seen_t.add(ot)
                clean.append({"time": ot, "open": b.open, "high": b.high, "low": b.low, "close": b.close})
            return {"bars": clean}

        try:
            bars_payload = _with_mt5(_fetch_bars)["bars"]
        except HTTPException as exc:
            mt5_error = str(exc.detail)
            market_closed = True

        # Respaldo al almacén Parquet local cuando MT5 no entrega velas o está desconectado
        if not bars_payload:
            from .models import Bar as _Bar

            if timeframe == "H4":
                df_h1 = warehouse.load_bars_df(symbol, "H1").tail(1200)
                if len(df_h1) > 0:
                    h1_list = [_Bar(symbol, "H1", int(r.open_time), int(r.close_time), float(r.open), float(r.high), float(r.low), float(r.close), int(getattr(r, "tick_volume", 0)), int(getattr(r, "spread", 0))) for r in df_h1.itertuples(index=False)]
                    h4_list = build_causal_h4_bars(h1_list, int(h1_list[-1].close_time))[-300:]
                    bars_payload = [{"time": int(b.open_time), "open": b.open, "high": b.high, "low": b.low, "close": b.close} for b in h4_list]
                    data_source = "HISTORIAL_PARQUET"
                    market_closed = True
            else:
                df_wh = warehouse.load_bars_df(symbol, timeframe)
                if len(df_wh) > 0:
                    tail = df_wh.tail(300)
                    seen_t = set()
                    for row in tail.itertuples(index=False):
                        ot = int(row.open_time)
                        if ot in seen_t:
                            continue
                        seen_t.add(ot)
                        bars_payload.append({"time": ot, "open": float(row.open), "high": float(row.high), "low": float(row.low), "close": float(row.close)})
                    data_source = "HISTORIAL_PARQUET"
                    market_closed = True
            if bars_payload and data_source == "HISTORIAL_PARQUET":
                if not market_status_message:
                    market_status_message = (
                        f"Mercado cerrado / terminal MT5 no disponible ({mt5_error or 'sin feed vivo'}) — "
                        "mostrando últimas velas reales del almacén Parquet."
                    )
                if not m5_bars_raw:
                    m5_df = warehouse.load_bars_df(symbol, "M5").tail(900)
                    for r5 in m5_df.itertuples(index=False):
                        m5_bars_raw.append(_Bar(symbol, "M5", int(r5.open_time), int(r5.close_time), float(r5.open), float(r5.high), float(r5.low), float(r5.close), int(getattr(r5, "tick_volume", 0)), int(getattr(r5, "spread", 0))))
            elif not bars_payload and not market_status_message:
                market_status_message = mt5_error or f"Sin velas disponibles para {symbol} {timeframe}"

        # Niveles de liquidez válidos en el momento (sin niveles futuros en replay histórico!)
        if cutoff_utc is not None:
            levels = db.query_all(
                "SELECT * FROM liquidity_levels WHERE symbol = ? AND available_from_utc <= ? ORDER BY available_from_utc DESC LIMIT 40",
                (symbol, cutoff_utc),
            )
            sessions = db.query_all(
                "SELECT * FROM sessions WHERE symbol = ? AND start_utc <= ? ORDER BY start_utc DESC LIMIT 12",
                (symbol, cutoff_utc),
            )
            pivots = db.query_all(
                "SELECT * FROM pivots WHERE symbol = ? AND timeframe = ? AND confirmed_at_utc <= ? ORDER BY bar_open_time DESC LIMIT 40",
                (symbol, timeframe, cutoff_utc),
            )
            ors = db.query_all(
                "SELECT * FROM opening_ranges WHERE symbol = ? AND start_utc <= ? ORDER BY start_utc DESC LIMIT 5",
                (symbol, cutoff_utc),
            )
        else:
            levels = db.query_all(
                "SELECT * FROM liquidity_levels WHERE symbol = ? ORDER BY available_from_utc DESC LIMIT 40",
                (symbol,),
            )
            sessions = db.query_all(
                "SELECT * FROM sessions WHERE symbol = ? ORDER BY start_utc DESC LIMIT 12",
                (symbol,),
            )
            pivots = db.query_all(
                "SELECT * FROM pivots WHERE symbol = ? AND timeframe = ? ORDER BY bar_open_time DESC LIMIT 40",
                (symbol, timeframe),
            )
            ors = db.query_all(
                "SELECT * FROM opening_ranges WHERE symbol = ? ORDER BY start_utc DESC LIMIT 5",
                (symbol,),
            )

        # Solo lectura: si la DB viva aún no tiene niveles calculados por el motor pero hay >= 40 barras M5, calcularlos visualmente desde liquidity.py
        m15_bars_raw: list[Any] = []
        if not levels or timeframe == "M15" or not pivots:
            from .models import Bar as _Bar15

            if data_source == "HISTORIAL_PARQUET" or market_closed:
                m15_df = warehouse.load_bars_df(symbol, "M15").tail(320)
                m15_bars_raw = [
                    _Bar15(symbol, "M15", int(r15.open_time), int(r15.close_time), float(r15.open), float(r15.high), float(r15.low), float(r15.close), int(getattr(r15, "tick_volume", 0)), int(getattr(r15, "spread", 0)))
                    for r15 in m15_df.itertuples(index=False)
                ]
            else:
                try:
                    m15_bars_raw = _with_mt5(lambda gw: gw.get_bars(symbol, broker_sym, "M15", 320)) or []
                except HTTPException:
                    m15_df = warehouse.load_bars_df(symbol, "M15").tail(320)
                    m15_bars_raw = [
                        _Bar15(symbol, "M15", int(r15.open_time), int(r15.close_time), float(r15.open), float(r15.high), float(r15.low), float(r15.close), int(getattr(r15, "tick_volume", 0)), int(getattr(r15, "spread", 0)))
                        for r15 in m15_df.itertuples(index=False)
                    ]

        if not levels and not sessions and len(m5_bars_raw) >= 40:
            ref_ts = int(m5_bars_raw[-1].close_time)
            comp_sess, comp_lvls = compute_sessions_and_liquidity(
                symbol,
                m5_bars_raw,
                ref_ts,
                tick_size_fallback,
                int(c["strategy_liquidity"]["level_consolidate_ticks"]),
                {},
                m15_bars=m15_bars_raw or None,
                cfg=c.get("strategy_liquidity") or {},
            )
            sessions = [
                {
                    "session_id": s.session_id,
                    "symbol": s.symbol,
                    "session_name": s.session_name,
                    "operational_date": s.operational_date,
                    "start_utc": s.start_utc,
                    "end_utc": s.end_utc,
                    "high": s.high,
                    "low": s.low,
                    "status": s.status,
                }
                for s in comp_sess[-12:]
            ]
            levels = [
                {
                    "level_id": lv.level_id,
                    "symbol": lv.symbol,
                    "level_type": lv.level_type,
                    "category": lv.category,
                    "direction_side": lv.direction_side,
                    "price": lv.price,
                    "zone_low": lv.zone_low,
                    "zone_high": lv.zone_high,
                    "formed_at_utc": lv.formed_at_utc,
                    "available_from_utc": lv.available_from_utc,
                    "confirmed_at_utc": lv.confirmed_at_utc,
                    "expires_at_utc": lv.expires_at_utc,
                    "constituent_pivots_json": json.dumps(lv.constituent_pivots or []),
                    "origin_session": lv.origin_session,
                    "operational_date": lv.operational_date,
                    "status": lv.status.value,
                    "merged_labels_json": json.dumps(lv.merged_labels or [lv.level_type]),
                }
                for lv in comp_lvls[-40:]
            ]
            if symbol == "NAS100" and not ors:
                from .models import Bar as _BarOrb

                or_m1_df = warehouse.load_bars_df("NAS100", "M1").tail(1500)
                or_m1_bars = [
                    _BarOrb("NAS100", "M1", int(r.open_time), int(r.close_time), float(r.open), float(r.high), float(r.low), float(r.close), int(getattr(r, "tick_volume", 0)), int(getattr(r, "spread", 0)))
                    for r in or_m1_df.itertuples(index=False)
                ] if len(or_m1_df) > 0 else m5_bars_raw
                orb_ro = NasdaqORBEngine(c).evaluate_opening_range(or_m1_bars, ref_ts, [])
                ors = [
                    {
                        "or_id": orb_ro.or_id,
                        "symbol": orb_ro.symbol,
                        "operational_date": orb_ro.operational_date,
                        "start_utc": orb_ro.start_utc,
                        "end_utc": orb_ro.end_utc,
                        "or_high": orb_ro.or_high,
                        "or_low": orb_ro.or_low,
                        "amplitude": orb_ro.amplitude,
                        "status": orb_ro.status,
                    }
                ]

        if not pivots and len(bars_payload) >= 10:
            from .models import Bar as _Bar2

            tf_s = TIMEFRAME_SECONDS[timeframe]
            p_bars = [_Bar2(symbol, timeframe, int(b["time"]), int(b["time"]) + tf_s, float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])) for b in bars_payload]
            ref_p_ts = p_bars[-1].close_time
            pivots = [
                {
                    "pivot_id": f"{symbol}:{timeframe}:{pv.bar_open_time}",
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "kind": pv.kind,
                    "price": pv.price,
                    "bar_open_time": pv.bar_open_time,
                    "bar_close_time": pv.bar_close_time,
                    "confirmed_at_utc": pv.confirmed_at_utc,
                }
                for pv in detect_pivots(p_bars, 2, 2, ref_p_ts)[-40:]
            ]

        m15_pivots = db.query_all(
            "SELECT * FROM pivots WHERE symbol = ? AND timeframe = 'M15' ORDER BY bar_open_time DESC LIMIT 30",
            (symbol,),
        )
        if not m15_pivots and len(m15_bars_raw) >= 10:
            ref_15_ts = m15_bars_raw[-1].close_time
            m15_pivots = [
                {
                    "pivot_id": f"{symbol}:M15:{pv.bar_open_time}",
                    "symbol": symbol,
                    "timeframe": "M15",
                    "kind": pv.kind,
                    "price": pv.price,
                    "bar_open_time": pv.bar_open_time,
                    "bar_close_time": pv.bar_close_time,
                    "confirmed_at_utc": pv.confirmed_at_utc,
                }
                for pv in detect_pivots(m15_bars_raw, 2, 2, ref_15_ts)[-30:]
            ]

        setups = db.query_all(
            "SELECT * FROM setups WHERE symbol = ? ORDER BY created_utc DESC LIMIT 30",
            (symbol,),
        )
        trades = db.query_all(
            "SELECT * FROM positions WHERE symbol = ? AND modality = ? ORDER BY open_time_utc DESC LIMIT 30",
            (symbol, modality),
        )
        selected_setup = None
        transitions: list[dict[str, Any]] = []
        if trade_obj is not None and trade_obj.get("setup_id"):
            sid = str(trade_obj["setup_id"])
            selected_setup = db.query_one("SELECT * FROM setups WHERE setup_id=?", (sid,))
            transitions = db.query_all("SELECT * FROM setup_transitions WHERE setup_id=? ORDER BY id ASC", (sid,))
            if selected_setup is not None:
                setups = [selected_setup]

        last_bar_arg = (
            datetime.fromtimestamp(int(bars_payload[-1]["time"]), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M ART")
            if bars_payload
            else ""
        )

        try:
            smc_zones = db.query_all("SELECT * FROM smc_zones WHERE symbol = ? ORDER BY available_from_utc DESC LIMIT 40", (symbol,))
            smc_events = db.query_all("SELECT * FROM smc_events WHERE symbol = ? ORDER BY confirmed_at_utc DESC LIMIT 40", (symbol,))
            smc_orders = db.query_all("SELECT * FROM orders WHERE symbol = ? AND order_kind='LIMIT' ORDER BY rowid DESC LIMIT 20", (symbol,))
        except Exception:
            smc_zones, smc_events, smc_orders = [], [], []
        dealing_range_ctx = None
        if not smc_events and len(bars_payload) >= 12:
            from .models import Bar as _BarSmc
            tf_s2 = TIMEFRAME_SECONDS[timeframe]
            s_bars = [_BarSmc(symbol, timeframe, int(b["time"]), int(b["time"]) + tf_s2, float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])) for b in bars_payload]
            ref_smc_ts = s_bars[-1].close_time
            s_ctx = analyze_smc_structure(s_bars, timeframe, ref_smc_ts)
            smc_events = [e.to_dict() for e in s_ctx.events[-30:]]
            dr_obj = compute_dealing_range(s_ctx, ref_smc_ts)
            dealing_range_ctx = dr_obj.to_dict() if dr_obj else None
            if not smc_zones and timeframe in ("M5", "M15", "H1"):
                f_list = detect_fvgs_in_bars(s_bars, symbol, timeframe, ref_smc_ts, tick_size=tick_size_fallback)
                for z in f_list:
                    update_zone_lifecycle(z, s_bars, ref_smc_ts, tick_size=tick_size_fallback)
                smc_zones = [z.to_dict() for z in f_list[-30:]]
        h1_pivots = db.query_all("SELECT * FROM pivots WHERE symbol = ? AND timeframe = 'H1' ORDER BY bar_open_time DESC LIMIT 20", (symbol,))

        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "modality": modality,
            "mt5_error": mt5_error,
            "market_closed": market_closed,
            "market_status_message": market_status_message,
            "data_source": data_source,
            "last_bar_arg": last_bar_arg,
            "bars": bars_payload,
            "levels": levels,
            "sessions": sessions,
            "pivots": pivots,
            "m15_pivots": m15_pivots,
            "h1_pivots": h1_pivots,
            "smc_zones": smc_zones,
            "smc_events": smc_events,
            "smc_orders": smc_orders,
            "dealing_range": dealing_range_ctx,
            "opening_ranges": ors,
            "setups": setups,
            "selected_setup": selected_setup,
            "transitions": transitions,
            "trades": trades,
            "selected_trade": trade_obj,
        }

    @app.get("/api/history")
    def api_history(
        preset: str = Query("today"),
        from_date: str = Query("", alias="from"),
        to_date: str = Query("", alias="to"),
        symbol: str = Query(""),
        modality: str = Query(""),
        direction: str = Query(""),
        session_name: str = Query(""),
        result_filter: str = Query(""),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        try:
            return accounting.get_history_report(
                preset=preset,
                custom_from=from_date,
                custom_to=to_date,
                symbol=symbol,
                modality=modality,
                direction=direction,
                session_name=session_name,
                result_filter=result_filter,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/comparisons")
    def api_comparisons(
        preset: str = Query("all"),
        from_date: str = Query("", alias="from"),
        to_date: str = Query("", alias="to"),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        try:
            return accounting.get_comparisons_report(preset, from_date, to_date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/funnel")
    def api_live_funnel(
        symbol: str = Query(""),
        modality: str = Query(""),
        direction: str = Query(""),
        session: str = Query(""),
        liquidity_type: str = Query(""),
        setup_type: str = Query(""),
        rejection_code: str = Query(""),
        include_warmup: bool = Query(False),
        from_date: str = Query("", alias="from"),
        to_date: str = Query("", alias="to"),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        return AccountingService.compute_funnel_report(
            db,
            engine_version=ENGINE_VERSION,
            filters={
                "symbol": symbol,
                "modality": modality,
                "direction": direction,
                "session": session,
                "liquidity_type": liquidity_type,
                "setup_type": setup_type,
                "rejection_code": rejection_code,
                "include_warmup": include_warmup,
                "from_date": from_date,
                "to_date": to_date,
            },
        )

    @app.get("/api/excursions")
    def api_live_excursions(_sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        closed = db.query_all("SELECT * FROM positions WHERE status='CLOSED' ORDER BY close_time_utc DESC")
        return AccountingService.compute_excursion_audit(closed)

    @app.get("/api/setups/{setup_id}")
    def api_live_setup_detail(setup_id: str, _sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        detail = AccountingService.get_setup_detail(db, setup_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Setup no encontrado")
        return detail

    @app.get("/api/config")
    def api_get_config(_sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        return {
            "config": config_public_view(get_cfg()),
            "history": db.query_all("SELECT id, ts_utc, version, actor, note, before_json, after_json FROM config_versions ORDER BY id DESC LIMIT 30"),
        }

    @app.post("/api/config")
    def api_update_config(
        patch: dict[str, Any],
        sess: dict[str, Any] = Depends(require_csrf),
    ) -> dict[str, Any]:
        current = get_cfg()
        try:
            updated = apply_config_patch(current, patch)
            save_config_atomic(cfg_file, updated)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        with db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO config_versions(ts_utc, version, actor, before_json, after_json, note)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_iso_now(),
                    updated.get("version", "1.0.0"),
                    str(sess["username"]),
                    json.dumps(current, ensure_ascii=False),
                    json.dumps(updated, ensure_ascii=False),
                    "Actualización desde dashboard (no altera SL/TP/riesgo de posiciones ya abiertas)",
                ),
            )
        db.log_audit("INFO", "CONFIG_CHANGED", f"Configuración modificada atómicamente por {sess['username']}")
        return {"ok": True, "config": config_public_view(updated)}

    @app.get("/api/audit")
    def api_audit(
        category: str = Query(""),
        level: str = Query(""),
        q: str = Query(""),
        limit: int = Query(200, ge=1, le=1000),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        where = ["1=1"]
        params: list[Any] = []
        if category:
            where.append("category = ?")
            params.append(category)
        if level:
            where.append("level = ?")
            params.append(level)
        if q:
            where.append("(message LIKE ? OR detail_json LIKE ?)")
            params.extend([f"%{q}%", f"%{q}%"])
        params.append(limit)
        rows = db.query_all(
            f"SELECT * FROM audit_events WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
            tuple(params),
        )
        return {"events": rows}

    @app.get("/api/export/{kind}")
    def api_export(
        kind: str,
        preset: str = Query("all"),
        from_date: str = Query("", alias="from"),
        to_date: str = Query("", alias="to"),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> Response:
        ts_tag = datetime.now(tz=TZ_ARG).strftime("%Y%m%d_%H%M%S")
        if kind == "trades.csv":
            data = exports.export_trades_csv(preset, from_date, to_date)
            return Response(data, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f"attachment; filename=nanoliquidity_operaciones_{ts_tag}.csv"})
        if kind == "deals.csv":
            data = exports.export_deals_csv(preset, from_date, to_date)
            return Response(data, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f"attachment; filename=nanoliquidity_deals_{ts_tag}.csv"})
        if kind == "signals.csv":
            data = exports.export_signals_csv(preset, from_date, to_date)
            return Response(data, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f"attachment; filename=nanoliquidity_senales_{ts_tag}.csv"})
        if kind == "setups.json":
            data = exports.export_setups_json(preset, from_date, to_date)
            return Response(data, media_type="application/json", headers={"Content-Disposition": f"attachment; filename=nanoliquidity_setups_{ts_tag}.json"})
        if kind == "stats.json":
            data = exports.export_stats_json(preset, from_date, to_date)
            return Response(data, media_type="application/json", headers={"Content-Disposition": f"attachment; filename=nanoliquidity_estadisticas_{ts_tag}.json"})
        if kind == "config.json":
            data = exports.export_config_json()
            return Response(data, media_type="application/json", headers={"Content-Disposition": f"attachment; filename=nanoliquidity_config_{ts_tag}.json"})
        if kind == "audit.json":
            data = exports.export_audit_report(preset, from_date, to_date)
            return Response(data, media_type="application/json", headers={"Content-Disposition": f"attachment; filename=nanoliquidity_auditoria_{ts_tag}.json"})
        if kind == "diagnostic.zip":
            data = exports.export_diagnostic_zip(preset, from_date, to_date)
            return Response(data, media_type="application/zip", headers={"Content-Disposition": f"attachment; filename=nanoliquidity_diagnostico_{ts_tag}.zip"})
        raise HTTPException(status_code=404, detail="Formato de exportación no encontrado")

    # =========================================================================
    # BACKTESTING CON MOTOR ÚNICO Y ALMACÉN HISTÓRICO PARQUET
    # =========================================================================
    warehouse = HistoryWarehouse(cfg_file.parent / "data" / "history")
    bt_store = BacktestStore(cfg_file.parent / "data" / "backtests")
    bt_runner = BacktestRunner(cfg_file, warehouse, bt_store, root_dir=ROOT_DIR)
    dl_lock = threading.Lock()
    dl_state: dict[str, Any] = {
        "running": False,
        "cancel_requested": False,
        "stage": "INACTIVO",
        "detail": "",
        "error": "",
        "started_utc": None,
        "finished_utc": None,
    }
    bt_threads: dict[str, threading.Thread] = {}

    def _format_cov(cov_obj: Any) -> dict[str, Any]:
        d = asdict(cov_obj)
        for it in d.get("items", []):
            it["earliest_arg"] = (
                datetime.fromtimestamp(int(it["earliest_utc"]), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M ART")
                if it.get("earliest_utc")
                else "—"
            )
            it["latest_arg"] = (
                datetime.fromtimestamp(int(it["latest_utc"]), tz=UTC).astimezone(TZ_ARG).strftime("%Y-%m-%d %H:%M ART")
                if it.get("latest_utc")
                else "—"
            )
        return d

    @app.get("/api/backtest/coverage")
    def api_backtest_coverage(
        refresh: bool = Query(False),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        cov = warehouse.rebuild_coverage_and_integrity() if refresh else warehouse.get_cached_coverage(recompute_if_empty=True)
        return {
            "coverage": _format_cov(cov),
            "download_state": dict(dl_state),
            "code_manifest": compute_code_manifest(ROOT_DIR),
        }

    @app.post("/api/backtest/history/download")
    def api_backtest_download_history(
        body: HistoryDownloadBody,
        _sess: dict[str, Any] = Depends(require_csrf),
    ) -> dict[str, Any]:
        with dl_lock:
            if dl_state["running"]:
                raise HTTPException(status_code=409, detail="Ya hay una descarga histórica en ejecución")
            dl_state.update(
                {
                    "running": True,
                    "cancel_requested": False,
                    "stage": "INICIANDO",
                    "detail": "Conectando con MT5 e inspeccionando historial...",
                    "error": "",
                    "started_utc": utc_iso_now(),
                    "finished_utc": None,
                }
            )

        def _worker() -> None:
            try:
                gw: MT5Gateway = app.state.gw_factory() if app.state.gw_factory else RealMT5Gateway()
                dl = HistoricalDownloader(warehouse, get_cfg(), gw=gw)

                def _pcb(info: dict[str, Any]) -> None:
                    with dl_lock:
                        dl_state["stage"] = str(info.get("stage", "DESCARGANDO"))
                        dl_state["detail"] = f"{info.get('symbol', '')} {info.get('kind', '')} ({info.get('rows', 0)} filas)"

                dl.download_all(
                    include_ticks=body.include_ticks,
                    include_calendar=body.include_calendar,
                    progress_cb=_pcb,
                    cancel_check=lambda: bool(dl_state["cancel_requested"]),
                )
                with dl_lock:
                    dl_state["stage"] = "CANCELADO" if dl_state["cancel_requested"] else "COMPLETADO"
            except Exception as exc:
                with dl_lock:
                    dl_state["stage"] = "ERROR"
                    dl_state["error"] = str(exc)
            finally:
                with dl_lock:
                    dl_state["running"] = False
                    dl_state["finished_utc"] = utc_iso_now()

        threading.Thread(target=_worker, daemon=True, name="nl-history-dl").start()
        return {"started": True}

    @app.post("/api/backtest/history/cancel")
    def api_backtest_cancel_history(_sess: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
        with dl_lock:
            dl_state["cancel_requested"] = True
        return {"cancel_requested": True}

    @app.get("/api/backtest/runs")
    def api_backtest_runs(_sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        runs = bt_store.list_runs(limit=50)
        return {"runs": runs}

    def _resolve_bt_window(body: BacktestStartBody, cov: Any) -> tuple[int, int]:
        from datetime import date as _date

        if body.period_preset == "max_high_fidelity":
            w = cov.joint_high_fidelity_period
            if not w.get("available"):
                raise HTTPException(status_code=400, detail=f"Sin período conjunto de alta fidelidad disponible: {w.get('reason')}")
            return int(w["start_utc"]), int(w["end_utc"])
        if body.period_preset == "max_m1":
            w = cov.joint_m1_bar_period
            if not w.get("available"):
                raise HTTPException(status_code=400, detail=f"Sin período conjunto M1 disponible: {w.get('reason')}")
            return int(w["start_utc"]), int(w["end_utc"])
        if body.period_preset == "custom":
            try:
                d_from = _date.fromisoformat(body.from_date)
                d_to = _date.fromisoformat(body.to_date)
            except Exception:
                raise HTTPException(status_code=400, detail="Fechas personalizadas inválidas (formato YYYY-MM-DD)")
            s_u, _ = arg_date_bounds(d_from)
            _, e_u = arg_date_bounds(d_to)
            return s_u, e_u - 1
        raise HTTPException(status_code=400, detail="period_preset inválido")

    @app.post("/api/backtest/runs/start")
    def api_backtest_start(
        body: BacktestStartBody,
        _sess: dict[str, Any] = Depends(require_csrf),
    ) -> dict[str, Any]:
        cov = warehouse.get_cached_coverage(recompute_if_empty=True)
        start_u, end_u = _resolve_bt_window(body, cov)
        c_live = get_cfg()
        bt_cfg = BacktestRunConfig(
            start_utc=start_u,
            end_utc=end_u,
            warmup_days=int(body.warmup_days),
            modalities=list(body.modalities),
            initial_capital_usd=float(body.initial_capital_usd),
            risk_per_trade_usd=float(body.risk_per_trade_usd),
            daily_budget_usd=float(body.daily_budget_usd),
            daily_target_usd=float(body.daily_target_usd),
            min_rr=float(body.min_rr),
            latency_ms=int(body.latency_ms),
            extra_slippage_ticks=int(body.extra_slippage_ticks),
            commission_round_trip_per_lot=dict(c_live["execution"]["commission_round_trip_per_lot"]),
            use_ticks_if_available=bool(body.use_ticks_if_available),
            apply_news_filter=bool(body.apply_news_filter),
            note=body.note.strip(),
        )
        try:
            bt_cfg.validate()
            warmup_start, *_rest, cov_snap = bt_runner.load_historical_inputs(bt_cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        code_manifest = compute_code_manifest(ROOT_DIR)
        run_id = bt_store.create_run(bt_cfg, code_manifest, cov_snap, warmup_start)

        if body.sync:
            res = bt_runner.run(bt_cfg, run_id=run_id)
            return {"run_id": run_id, "status": res["status"]}

        def _bg() -> None:
            try:
                bt_runner.run(bt_cfg, run_id=run_id)
            except Exception:
                pass

        th = threading.Thread(target=_bg, daemon=True, name=f"nl-bt-{run_id}")
        bt_threads[run_id] = th
        th.start()
        return {"run_id": run_id, "status": "QUEUED"}

    @app.post("/api/backtest/runs/{run_id}/pause")
    def api_backtest_pause(run_id: str, _sess: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
        row = bt_store.get_run(run_id)
        if not row:
            raise HTTPException(status_code=404, detail="Corrida no encontrada")
        bt_store.request_pause(run_id)
        return {"run_id": run_id, "pause_requested": True}

    @app.post("/api/backtest/runs/{run_id}/resume")
    def api_backtest_resume(run_id: str, _sess: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
        row = bt_store.get_run(run_id)
        if not row:
            raise HTTPException(status_code=404, detail="Corrida no encontrada")
        if row["status"] != "PAUSED":
            raise HTTPException(status_code=409, detail=f"La corrida está en estado {row['status']}; solo se reanuda desde PAUSED")
        rec_audit = audit_run_recovery(bt_store, run_id)
        if not rec_audit.get("recoverable"):
            reasons = "; ".join(rec_audit.get("reasons") or ["Checkpoint inconsistente"])
            raise HTTPException(status_code=409, detail=f"Reanudación segura bloqueada (requiere reinicio): {reasons}")
        raw_cfg = row.get("config") or {}
        bt_cfg = BacktestRunConfig(**raw_cfg)

        def _bg_resume() -> None:
            try:
                bt_runner.run(bt_cfg, run_id=run_id, resume=True)
            except Exception:
                pass

        th = threading.Thread(target=_bg_resume, daemon=True, name=f"nl-bt-res-{run_id}")
        bt_threads[run_id] = th
        th.start()
        return {"run_id": run_id, "resuming": True}

    @app.post("/api/backtest/runs/{run_id}/cancel")
    def api_backtest_cancel(run_id: str, _sess: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
        row = bt_store.get_run(run_id)
        if not row:
            raise HTTPException(status_code=404, detail="Corrida no encontrada")
        if row["status"] in ("PAUSED", "QUEUED"):
            bt_store.update_run(run_id, status="CANCELLED", phase="CANCELADO", cancel_requested=1, finished_utc=utc_iso_now())
        else:
            bt_store.request_cancel(run_id)
        return {"run_id": run_id, "cancel_requested": True}

    @app.get("/api/backtest/runs/{run_id}/error")
    def api_backtest_error_diag(run_id: str, _sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        diag = get_run_error_diagnostic(bt_store, run_id)
        if diag is None:
            raise HTTPException(status_code=404, detail="Corrida no encontrada")
        return diag

    @app.get("/api/backtest/runs/{run_id}/error/download")
    def api_backtest_error_download(run_id: str, _sess: dict[str, Any] = Depends(require_auth)) -> Response:
        diag = get_run_error_diagnostic(bt_store, run_id)
        if diag is None:
            raise HTTPException(status_code=404, detail="Corrida no encontrada")
        raw = json.dumps(diag, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        return Response(
            content=raw,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="error_diagnostic_{run_id}.json"'},
        )

    @app.get("/api/backtest/runs/{run_id}")
    def api_backtest_detail(run_id: str, _sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        try:
            return load_backtest_report(bt_store, run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/backtest/runs/{run_id}/funnel")
    def api_backtest_funnel(
        run_id: str,
        symbol: str = Query(""),
        modality: str = Query(""),
        direction: str = Query(""),
        session: str = Query(""),
        liquidity_type: str = Query(""),
        setup_type: str = Query(""),
        rejection_code: str = Query(""),
        include_warmup: bool = Query(False),
        from_date: str = Query("", alias="from"),
        to_date: str = Query("", alias="to"),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        row = bt_store.get_run(run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Corrida no encontrada")
        _, dp = _resolve_run_files(bt_store, row)
        if not dp.exists():
            raise HTTPException(status_code=404, detail="Base SQLite del backtest no encontrada")
        run_db = Database(dp, read_only=True)
        ver = str(row.get("engine_version") or "1.0.0")
        cfg_obj = row.get("config") or {}
        act_start = int(cfg_obj["start_utc"]) if cfg_obj.get("start_utc") else None
        return AccountingService.compute_funnel_report(
            run_db,
            engine_version=ver,
            active_start_utc=act_start,
            filters={
                "symbol": symbol,
                "modality": modality,
                "direction": direction,
                "session": session,
                "liquidity_type": liquidity_type,
                "setup_type": setup_type,
                "rejection_code": rejection_code,
                "include_warmup": include_warmup,
                "from_date": from_date,
                "to_date": to_date,
            },
        )

    @app.get("/api/backtest/runs/{run_id}/excursions")
    def api_backtest_excursions(run_id: str, _sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        try:
            rep = load_backtest_report(bt_store, run_id)
            return rep.get("excursion_audit") or AccountingService.compute_excursion_audit(rep.get("trades") or [])
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/backtest/runs/{run_id}/setups/{setup_id}")
    def api_backtest_setup_detail(run_id: str, setup_id: str, _sess: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
        row = bt_store.get_run(run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Corrida no encontrada")
        _, dp = _resolve_run_files(bt_store, row)
        run_db = Database(dp, read_only=True)
        detail = AccountingService.get_setup_detail(run_db, setup_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Setup no encontrado")
        return detail

    @app.get("/api/backtest/runs/{run_id}/chart/{position_id}")
    def api_backtest_trade_chart(
        run_id: str,
        position_id: int,
        timeframe: str = Query("M5"),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        try:
            return get_backtest_trade_chart(warehouse, bt_store, run_id, position_id, timeframe)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/backtest/runs/{run_id}/setups/{setup_id}/chart")
    def api_backtest_setup_chart(
        run_id: str,
        setup_id: str,
        timeframe: str = Query("M1"),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> dict[str, Any]:
        try:
            return get_backtest_setup_chart(warehouse, bt_store, run_id, setup_id, timeframe)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/backtest/runs/{run_id}/trade-image/{position_id}")
    def api_backtest_trade_image(
        run_id: str,
        position_id: int,
        tf: str = Query("M15"),
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> Response:
        if tf not in ("M1", "M15"):
            raise HTTPException(status_code=400, detail="La imagen de auditoría admite únicamente M15 o M1")
        try:
            payload = get_backtest_trade_chart(warehouse, bt_store, run_id, position_id, tf)
            png_bytes = render_trade_png(payload, tf)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return Response(
            png_bytes,
            media_type="image/png",
            headers={"Content-Disposition": f"attachment; filename=op_{position_id}_{tf}.png"},
        )

    @app.get("/api/backtest/runs/{run_id}/export/visual-audit.zip")
    def api_backtest_visual_audit_zip(
        run_id: str,
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> Response:
        try:
            fn, zip_bytes = build_visual_audit_zip(warehouse, bt_store, run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return Response(
            zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename={fn}"},
        )

    @app.get("/api/backtest/runs/{run_id}/export/{kind}")
    def api_backtest_export(
        run_id: str,
        kind: str,
        _sess: dict[str, Any] = Depends(require_auth),
    ) -> Response:
        try:
            fn, media, raw = export_backtest_data(bt_store, run_id, kind)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return Response(raw, media_type=media, headers={"Content-Disposition": f"attachment; filename={fn}"})

    return app


def main() -> None:
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="Dashboard FastAPI NanoLiquidity V1.0")
    parser.add_argument("--config", default=str(ROOT_DIR / "config.json"))
    args = parser.parse_args()
    cfg = load_config(args.config)
    app = create_app(args.config)
    uvicorn.run(
        app,
        host=cfg["dashboard"]["host"],
        port=int(cfg["dashboard"]["port"]),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
