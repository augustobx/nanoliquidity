"""Utilidad CLI para administrar credenciales locales del dashboard de NanoLiquidity."""

from __future__ import annotations

import argparse
from pathlib import Path

from .config import load_config, utc_iso_now
from .dashboard_api import hash_password
from .db import Database

ROOT_DIR = Path(__file__).resolve().parent.parent


def main() -> None:
    parser = argparse.ArgumentParser(description="Gestión de credenciales locales del dashboard NanoLiquidity")
    parser.add_argument("--config", default=str(ROOT_DIR / "config.json"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_set = sub.add_parser("set-user", help="Crear o actualizar contraseña de un usuario operador")
    p_set.add_argument("--username", required=True)
    p_set.add_argument("--password", required=True)

    args = parser.parse_args()
    cfg = load_config(args.config)
    db_path = Path(cfg["db_path"])
    if not db_path.is_absolute():
        db_path = Path(args.config).parent / db_path
    db = Database(db_path)

    if args.cmd == "set-user":
        uname = args.username.strip()
        if len(uname) < 3 or len(args.password) < 8:
            raise SystemExit("Error: usuario mínimo 3 caracteres y contraseña mínima 8 caracteres.")
        now = utc_iso_now()
        with db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO auth_users(username, password_hash, role, created_utc, updated_utc)
                VALUES(?, ?, 'OWNER', ?, ?)
                ON CONFLICT(username) DO UPDATE SET password_hash=excluded.password_hash, updated_utc=excluded.updated_utc
                """,
                (uname, hash_password(args.password), now, now),
            )
            conn.execute("DELETE FROM auth_sessions WHERE username = ?", (uname,))
        db.log_audit("INFO", "AUTH_CLI", f"Credenciales actualizadas por CLI para {uname}")
        print(f"Usuario '{uname}' configurado correctamente.")


if __name__ == "__main__":
    main()
