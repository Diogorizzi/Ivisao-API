"""
Agentes no banco: configuração publicada (com histórico de versões), rascunho, perguntas-teste e auditoria.

O arquivo config/agents.yaml passa a ser só a semente: na primeira subida, cada agente dele vira a versão 1.
Depois disso, quem manda é o banco (editado pelo painel /admin/agents).
"""
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from agno.utils.string import generate_id_from_name

from src.admin.db import _conn


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def slug_for(name: str) -> str:
    """Mesmo id que o Agno dá ao agente (é o id usado nas URLs e no chat)."""
    return generate_id_from_name(name.strip())


def ensure_tables() -> None:
    with _conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agent_configs (
                slug TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'active',      -- active | archived
                published_version INTEGER NOT NULL DEFAULT 0, -- 0 = nunca publicado
                draft TEXT,                                   -- JSON do rascunho em edição
                draft_test TEXT,                              -- JSON do último teste do rascunho
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agent_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL,
                version INTEGER NOT NULL,
                config TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (slug, version)
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agent_tests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL,
                question TEXT NOT NULL,
                must_include TEXT NOT NULL DEFAULT '[]',
                must_not_include TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT ''
            )""")


# ---------- auditoria ----------
def audit(action: str, target: str, detail: str = "") -> None:
    with _conn() as conn:
        conn.execute("INSERT INTO admin_audit (ts, action, target, detail) VALUES (?, ?, ?, ?)",
                     (_now(), action, target, detail[:2000]))


def recent_audit(limit: int = 30, prefix: str = "") -> List[sqlite3.Row]:
    with _conn() as conn:
        if prefix:
            return conn.execute("SELECT * FROM admin_audit WHERE action LIKE ? ORDER BY id DESC LIMIT ?",
                                (prefix + "%", limit)).fetchall()
        return conn.execute("SELECT * FROM admin_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


# ---------- agentes ----------
def count_agents() -> int:
    with _conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM agent_configs").fetchone()[0]


def list_agents() -> List[Dict[str, Any]]:
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM agent_configs ORDER BY status, name COLLATE NOCASE").fetchall()
        out = []
        for r in rows:
            pub = _version_config(conn, r["slug"], r["published_version"]) if r["published_version"] else None
            draft = json.loads(r["draft"]) if r["draft"] else None
            out.append({"slug": r["slug"], "name": r["name"], "status": r["status"],
                        "published_version": r["published_version"], "has_draft": draft is not None,
                        "department": (pub or draft or {}).get("department"),
                        "description": (pub or draft or {}).get("description", ""),
                        "updated_at": r["updated_at"]})
        return out


def _version_config(conn: sqlite3.Connection, slug: str, version: int) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT config FROM agent_versions WHERE slug = ? AND version = ?", (slug, version)).fetchone()
    return json.loads(row["config"]) if row else None


def get_agent(slug: str) -> Optional[Dict[str, Any]]:
    with _conn() as conn:
        r = conn.execute("SELECT * FROM agent_configs WHERE slug = ?", (slug,)).fetchone()
        if not r:
            return None
        return {
            "slug": r["slug"], "name": r["name"], "status": r["status"], "published_version": r["published_version"],
            "published": _version_config(conn, slug, r["published_version"]) if r["published_version"] else None,
            "draft": json.loads(r["draft"]) if r["draft"] else None,
            "draft_test": json.loads(r["draft_test"]) if r["draft_test"] else None,
            "created_at": r["created_at"], "updated_at": r["updated_at"],
        }


def create_agent(config: Dict[str, Any], as_published: bool = False, note: str = "") -> str:
    """Cria o agente. Rascunho por padrão; `as_published` grava direto a versão 1 (usado na importação do YAML)."""
    slug = slug_for(config["name"])
    now = _now()
    with _conn() as conn:
        conn.execute("INSERT INTO agent_configs (slug, name, status, published_version, draft, created_at, updated_at) "
                     "VALUES (?, ?, 'active', ?, ?, ?, ?)",
                     (slug, config["name"].strip(), 1 if as_published else 0,
                      None if as_published else json.dumps(config, ensure_ascii=False), now, now))
        if as_published:
            conn.execute("INSERT INTO agent_versions (slug, version, config, note, created_at) VALUES (?, 1, ?, ?, ?)",
                         (slug, json.dumps(config, ensure_ascii=False), note, now))
    return slug


def save_draft(slug: str, config: Dict[str, Any]) -> None:
    with _conn() as conn:
        conn.execute("UPDATE agent_configs SET draft = ?, draft_test = NULL, updated_at = ? WHERE slug = ?",
                     (json.dumps(config, ensure_ascii=False), _now(), slug))


def discard_draft(slug: str) -> None:
    with _conn() as conn:
        conn.execute("UPDATE agent_configs SET draft = NULL, draft_test = NULL, updated_at = ? WHERE slug = ?",
                     (_now(), slug))


def save_draft_test(slug: str, result: Dict[str, Any]) -> None:
    with _conn() as conn:
        conn.execute("UPDATE agent_configs SET draft_test = ? WHERE slug = ?",
                     (json.dumps(result, ensure_ascii=False), slug))


def publish_version(slug: str, config: Dict[str, Any], note: str = "") -> int:
    """Grava a configuração como nova versão publicada e limpa o rascunho."""
    now = _now()
    with _conn() as conn:
        v = conn.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM agent_versions WHERE slug = ?", (slug,)).fetchone()[0]
        conn.execute("INSERT INTO agent_versions (slug, version, config, note, created_at) VALUES (?, ?, ?, ?, ?)",
                     (slug, v, json.dumps(config, ensure_ascii=False), note, now))
        conn.execute("UPDATE agent_configs SET published_version = ?, draft = NULL, draft_test = NULL, "
                     "status = 'active', updated_at = ? WHERE slug = ?", (v, now, slug))
        return v


def list_versions(slug: str) -> List[Dict[str, Any]]:
    with _conn() as conn:
        rows = conn.execute("SELECT version, config, note, created_at FROM agent_versions WHERE slug = ? "
                            "ORDER BY version DESC", (slug,)).fetchall()
        return [{"version": r["version"], "config": json.loads(r["config"]), "note": r["note"],
                 "created_at": r["created_at"]} for r in rows]


def set_status(slug: str, status: str) -> None:
    with _conn() as conn:
        conn.execute("UPDATE agent_configs SET status = ?, updated_at = ? WHERE slug = ?", (status, _now(), slug))


def active_published_configs() -> List[Dict[str, Any]]:
    """Configuração publicada de cada agente ativo (o que está no ar)."""
    with _conn() as conn:
        rows = conn.execute("SELECT slug, published_version FROM agent_configs "
                            "WHERE status = 'active' AND published_version > 0 ORDER BY rowid").fetchall()
        return [_version_config(conn, r["slug"], r["published_version"]) for r in rows]


# ---------- perguntas-teste ----------
def list_tests(slug: str) -> List[Dict[str, Any]]:
    with _conn() as conn:
        return [{"id": r["id"], "question": r["question"], "must_include": json.loads(r["must_include"]),
                 "must_not_include": json.loads(r["must_not_include"])}
                for r in conn.execute("SELECT * FROM agent_tests WHERE slug = ? ORDER BY id", (slug,)).fetchall()]


def add_test(slug: str, question: str, must_include: List[str], must_not_include: List[str]) -> None:
    with _conn() as conn:
        conn.execute("INSERT INTO agent_tests (slug, question, must_include, must_not_include, created_at) "
                     "VALUES (?, ?, ?, ?, ?)",
                     (slug, question.strip(), json.dumps(must_include, ensure_ascii=False),
                      json.dumps(must_not_include, ensure_ascii=False), _now()))


def delete_test(slug: str, test_id: int) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM agent_tests WHERE slug = ? AND id = ?", (slug, test_id))
