"""
Usuários do chat interno: login, senha e setores permitidos.
Mesmo arquivo SQLite do restante do admin (agno.db).
"""
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional, Set

from src.admin.db import _conn


@dataclass
class ChatUser:
    id: str
    username: str
    display_name: str
    password_hash: str
    full_access: bool
    active: bool
    must_change_password: bool
    token_version: int
    created_at: str
    last_login: Optional[str]
    slugs: Set[str] = field(default_factory=set)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def ensure_tables() -> None:
    with _conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                full_access INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                must_change_password INTEGER NOT NULL DEFAULT 1,
                token_version INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                last_login TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_user_departments (
                user_id TEXT NOT NULL,
                slug TEXT NOT NULL,
                PRIMARY KEY (user_id, slug)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_password_requests (
                user_id TEXT PRIMARY KEY,
                requested_at TEXT NOT NULL
            )
            """
        )


# ---------- pedidos de "esqueci minha senha" (um aberto por pessoa) ----------

def add_password_request(user_id: str) -> bool:
    """True se é um pedido novo; False se a pessoa já tinha um aguardando."""
    with _conn() as conn:
        cur = conn.execute("INSERT OR IGNORE INTO chat_password_requests (user_id, requested_at) VALUES (?, ?)",
                           (user_id, _now()))
        return cur.rowcount == 1


def password_requests() -> List[sqlite3.Row]:
    with _conn() as conn:
        return conn.execute(
            "SELECT r.user_id, r.requested_at, u.username, u.display_name FROM chat_password_requests r "
            "JOIN chat_users u ON u.id = r.user_id ORDER BY r.requested_at"
        ).fetchall()


def close_password_request(user_id: str) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM chat_password_requests WHERE user_id = ?", (user_id,))


def _row_to_user(conn: sqlite3.Connection, row: sqlite3.Row) -> ChatUser:
    slugs = {r["slug"] for r in conn.execute("SELECT slug FROM chat_user_departments WHERE user_id = ?", (row["id"],))}
    return ChatUser(
        id=row["id"], username=row["username"], display_name=row["display_name"],
        password_hash=row["password_hash"], full_access=bool(row["full_access"]), active=bool(row["active"]),
        must_change_password=bool(row["must_change_password"]), token_version=row["token_version"],
        created_at=row["created_at"], last_login=row["last_login"], slugs=slugs,
    )


def get_by_id(user_id: str) -> Optional[ChatUser]:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM chat_users WHERE id = ?", (user_id,)).fetchone()
        return _row_to_user(conn, row) if row else None


def get_by_username(username: str) -> Optional[ChatUser]:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM chat_users WHERE username = ?", (username.strip(),)).fetchone()
        return _row_to_user(conn, row) if row else None


def list_users() -> List[ChatUser]:
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM chat_users ORDER BY display_name COLLATE NOCASE").fetchall()
        return [_row_to_user(conn, r) for r in rows]


def _set_slugs(conn: sqlite3.Connection, user_id: str, slugs: List[str]) -> None:
    conn.execute("DELETE FROM chat_user_departments WHERE user_id = ?", (user_id,))
    for s in sorted(set(slugs)):
        conn.execute("INSERT INTO chat_user_departments (user_id, slug) VALUES (?, ?)", (user_id, s))


def create_user(username: str, display_name: str, password_hash: str, full_access: bool,
                slugs: List[str], must_change_password: bool = True) -> ChatUser:
    """Levanta sqlite3.IntegrityError se o login já existir."""
    uid = str(uuid.uuid4())
    with _conn() as conn:
        conn.execute(
            "INSERT INTO chat_users (id, username, display_name, password_hash, full_access, active, "
            "must_change_password, token_version, created_at) VALUES (?, ?, ?, ?, ?, 1, ?, 0, ?)",
            (uid, username.strip(), display_name.strip(), password_hash, int(full_access),
             int(must_change_password), _now()),
        )
        _set_slugs(conn, uid, slugs)
    return get_by_id(uid)


def update_user(user_id: str, display_name: str, full_access: bool, active: bool, slugs: List[str]) -> None:
    """Desativar ou reduzir permissões invalida as sessões abertas (token_version + 1)."""
    with _conn() as conn:
        conn.execute(
            "UPDATE chat_users SET display_name = ?, full_access = ?, active = ?, token_version = token_version + 1 "
            "WHERE id = ?",
            (display_name.strip(), int(full_access), int(active), user_id),
        )
        _set_slugs(conn, user_id, slugs)


def set_password(user_id: str, password_hash: str, must_change_password: bool) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE chat_users SET password_hash = ?, must_change_password = ?, token_version = token_version + 1 "
            "WHERE id = ?",
            (password_hash, int(must_change_password), user_id),
        )


def touch_login(user_id: str) -> None:
    with _conn() as conn:
        conn.execute("UPDATE chat_users SET last_login = ? WHERE id = ?", (_now(), user_id))


def delete_user(user_id: str) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM chat_user_departments WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM chat_password_requests WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM chat_users WHERE id = ?", (user_id,))
