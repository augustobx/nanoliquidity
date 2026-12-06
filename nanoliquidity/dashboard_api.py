"""Backend FastAPI, WebSocket en tiempo real y autenticación local segura para el dashboard."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .accounting import AccountingService
from .calendar_service import EconomicCalendarService
from .config import apply_config_patch, config_public_view, load_config, save_config_atomic, utc_iso_now
from .db import Database
from .execution import ExecutionManager, NANOLIQUIDITY_MAGICS
from .exports import ExportService
from .models import CloseReason, ModalityId
from .mt5_gateway import MT5Gateway, RealMT5Gateway
from .risk import RiskBudgetManager
from .time_utils import TZ_ARG, UTC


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

    app = FastAPI(title="NanoLiquidity V1.0 Dashboard", docs_url=None, redoc_url=None)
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
        if timeframe not in ("M1", "M5", "M15", "H1"):
            raise HTTPException(status_code=400, detail="Temporalidad no válida")

        c = get_cfg()
        broker_sym = c["symbols"][symbol]["broker_symbol"]
        bars_payload: list[dict[str, Any]] = []
        mt5_error = ""

        trade_obj: dict[str, Any] | None = None
        cutoff_utc: int | None = None
        if trade_id is not None:
            trade_obj = db.query_one("SELECT * FROM positions WHERE position_id = ?", (trade_id,))
            if trade_obj is None:
                raise HTTPException(status_code=404, detail="Operación histórica no encontrada")
            symbol = str(trade_obj["symbol"])
            broker_sym = c["symbols"][symbol]["broker_symbol"]
            cutoff_utc = int(trade_obj["open_time_utc"])

        def _fetch_bars(gw: MT5Gateway) -> list[dict[str, Any]]:
            if trade_obj is not None:
                open_dt = datetime.fromtimestamp(int(trade_obj["open_time_utc"]) - 12 * 3600, tz=UTC)
                end_ts = int(trade_obj["close_time_utc"] or datetime.now(tz=UTC).timestamp()) + 2 * 3600
                end_dt = datetime.fromtimestamp(end_ts, tz=UTC)
                bars = gw.get_bars_range(symbol, broker_sym, timeframe, open_dt, end_dt) or []
            else:
                bars = gw.get_bars(symbol, broker_sym, timeframe, 300) or []
            return [
                {
                    "time": int(b.open_time),
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                }
                for b in bars
            ]

        try:
            bars_payload = _with_mt5(_fetch_bars)
        except HTTPException as exc:
            mt5_error = str(exc.detail)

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

        setups = db.query_all(
            "SELECT * FROM setups WHERE symbol = ? ORDER BY created_utc DESC LIMIT 30",
            (symbol,),
        )
        trades = db.query_all(
            "SELECT * FROM positions WHERE symbol = ? AND modality = ? ORDER BY open_time_utc DESC LIMIT 30",
            (symbol, modality),
        )

        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "modality": modality,
            "mt5_error": mt5_error,
            "bars": bars_payload,
            "levels": levels,
            "sessions": sessions,
            "pivots": pivots,
            "opening_ranges": ors,
            "setups": setups,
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
