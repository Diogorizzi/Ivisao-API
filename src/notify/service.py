"""
Aviso por e-mail aos administradores quando algo muda no sistema (agentes, base de documentos, usuários).

Como funciona
- Tudo que o painel registra em `admin_audit` é a fonte dos avisos. Este módulo NÃO é chamado dentro das
  rotas: uma thread lê o registro de tempos em tempos e manda UM e-mail-resumo com o que mudou. Assim um
  problema de e-mail nunca atrapalha publicar um agente ou subir um documento.
- Alterações próximas (ex.: 20 documentos subidos de uma vez) viram um único e-mail (NOTIFY_DIGEST_SECONDS).
- Se o envio falhar, tenta de novo em 5 minutos. O ponto até onde já foi avisado fica no banco, então um
  reinício do servidor não perde nem repete avisos.
- Alterações feitas enquanto os avisos estão desligados, sem SMTP ou sem destinatários NÃO são enviadas depois
  (evita despejar o histórico inteiro no dia em que alguém ligar).
- A senha do SMTP vive só no .env (settings.SMTP_PASSWORD); nada de segredo vai para o banco.
"""
import html
import logging
import re
import smtplib
import sqlite3
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from typing import Any, Dict, List, Optional, Tuple

from src.admin.db import _conn
from src.config.settings import settings

log = logging.getLogger("notify")

CATEGORIES = {
    "agentes": "Agentes (criar, publicar, voltar versão, desativar)",
    "base": "Base de documentos (enviar, apagar, restaurar, backups)",
    "usuarios": "Usuários do chat (criar, alterar, senha, pedidos de senha, excluir)",
}
RETRY_SECONDS = 300
TICK_SECONDS = 30
_EMAIL_RE = re.compile(r"^[^@\s<>,;\"']{1,64}@[^@\s<>,;\"']{1,100}\.[^@\s<>,;\"']{2,20}$")

# ação registrada -> (categoria, texto). {name}=nome do agente/setor, {detail}=detalhe, {target}=alvo bruto
_EVENTS = {
    "agente.criar":        ("agentes", "Agente criado: {name}. {detail}"),
    "agente.publicar":     ("agentes", "Agente publicado: {name} ({detail})"),
    "agente.voltar_versao": ("agentes", "Agente voltou a uma versão anterior: {name} ({detail})"),
    "agente.arquivar":     ("agentes", "Agente desativado: {name}"),
    "agente.reativar":     ("agentes", "Agente reativado: {name}"),
    "base.enviar_documento": ("base", "Documento enviado ao setor {name}: {detail}"),
    "base.apagar_documento": ("base", "Documento apagado do setor {name}: {detail}"),
    "base.apagar_setor":   ("base", "Setor apagado: {name} ({detail})"),
    "base.restaurar":      ("base", "Base restaurada a partir do backup {target} ({detail})"),
    "base.backup":         ("base", "Backup manual criado: {target}"),   # automáticos não avisam (são ruído)
    "base.backup_excluir": ("base", "Backup excluído: {target}"),
    "base.limpar_orfaos":  ("base", "Limpeza de trechos órfãos da base ({detail})"),
    "usuario.criar":       ("usuarios", "Usuário do chat criado: {target}. {detail}"),
    "usuario.atualizar":   ("usuarios", "Usuário do chat alterado: {target}. {detail}"),
    "usuario.senha":       ("usuarios", "Senha provisória redefinida para: {target}"),
    "usuario.senha_pedido": ("usuarios", "{target} esqueceu a senha e pediu uma nova. Atenda em Usuários."),
    "usuario.excluir":     ("usuarios", "Usuário do chat excluído: {target}"),
}
_LINKS = {"agentes": "/admin/agents", "base": "/admin/base", "usuarios": "/admin/users"}

_lock = threading.Lock()
_retry_at = 0.0
_thread: Optional[threading.Thread] = None
_stop = threading.Event()


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _local(ts: str) -> str:
    try:
        return (datetime.strptime(ts, "%Y-%m-%d %H:%M:%S") - timedelta(hours=3)).strftime("%d/%m/%Y %H:%M")
    except (ValueError, TypeError):
        return ts or ""


# ---------- banco ----------
def ensure_tables() -> None:
    with _conn() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS notify_recipients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL)""")
        conn.execute("CREATE TABLE IF NOT EXISTS notify_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS notify_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            kind TEXT NOT NULL,
            recipients INTEGER NOT NULL DEFAULT 0,
            events INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            error TEXT NOT NULL DEFAULT '')""")


def _get(key: str, default: Optional[str] = None) -> Optional[str]:
    with _conn() as conn:
        r = conn.execute("SELECT value FROM notify_state WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def _set(key: str, value: str) -> None:
    with _conn() as conn:
        conn.execute("INSERT INTO notify_state (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def is_enabled() -> bool:
    return _get("enabled", "1") == "1"


def enabled_categories() -> List[str]:
    raw = _get("categories")
    if raw is None:
        return list(CATEGORIES)
    return [c for c in raw.split(",") if c in CATEGORIES]


def save_config(enabled: bool, categories: List[str]) -> None:
    _set("enabled", "1" if enabled else "0")
    _set("categories", ",".join(c for c in categories if c in CATEGORIES))


def list_recipients() -> List[sqlite3.Row]:
    with _conn() as conn:
        return conn.execute("SELECT * FROM notify_recipients ORDER BY name COLLATE NOCASE, email").fetchall()


def active_emails() -> List[str]:
    with _conn() as conn:
        return [r["email"] for r in conn.execute("SELECT email FROM notify_recipients WHERE active=1 ORDER BY id")]


def add_recipient(email: str, name: str = "") -> str:
    """Devolve '' se deu certo, ou a mensagem do problema."""
    email = (email or "").strip().lower()
    name = re.sub(r"[\r\n\t]+", " ", (name or "")).strip()[:60]
    if not _EMAIL_RE.match(email):
        return "E-mail inválido. Confira o endereço (ex.: nome@empresa.com.br)."
    try:
        with _conn() as conn:
            conn.execute("INSERT INTO notify_recipients (email, name, active, created_at) VALUES (?, ?, 1, ?)",
                         (email, name, _now_utc()))
    except sqlite3.IntegrityError:
        return f"{email} já está na lista."
    return ""


def set_recipient_active(rid: int, active: bool) -> None:
    with _conn() as conn:
        conn.execute("UPDATE notify_recipients SET active=? WHERE id=?", (1 if active else 0, rid))


def delete_recipient(rid: int) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM notify_recipients WHERE id=?", (rid,))


def recent_log(limit: int = 15) -> List[sqlite3.Row]:
    with _conn() as conn:
        return conn.execute("SELECT * FROM notify_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def _log(kind: str, recipients: int, events: int, status: str, error: str = "") -> None:
    with _conn() as conn:
        conn.execute("INSERT INTO notify_log (ts, kind, recipients, events, status, error) VALUES (?,?,?,?,?,?)",
                     (_now_utc(), kind, recipients, events, status, error[:300]))
        conn.execute("DELETE FROM notify_log WHERE id NOT IN (SELECT id FROM notify_log ORDER BY id DESC LIMIT 200)")


# ---------- SMTP ----------
def smtp_status() -> Dict[str, Any]:
    """O que está configurado (sem mostrar a senha) e o que falta."""
    s = settings
    missing = []
    if not s.SMTP_HOST:
        missing.append("SMTP_HOST")
    if not (s.SMTP_FROM or s.SMTP_USER):
        missing.append("SMTP_FROM (ou SMTP_USER)")
    if s.SMTP_USER and not s.SMTP_PASSWORD:
        missing.append("SMTP_PASSWORD")
    return {
        "ready": not missing, "missing": missing, "host": s.SMTP_HOST, "port": s.SMTP_PORT,
        "security": s.SMTP_SECURITY, "user": s.SMTP_USER, "from": s.SMTP_FROM or s.SMTP_USER,
        "password_set": bool(s.SMTP_PASSWORD),
    }


def _smtp_send(msg: EmailMessage, to_addrs: List[str]) -> None:
    s = settings
    sec = (s.SMTP_SECURITY or "starttls").lower()
    ctx = ssl.create_default_context()
    if sec == "ssl":
        server = smtplib.SMTP_SSL(s.SMTP_HOST, s.SMTP_PORT, timeout=25, context=ctx)
    else:
        server = smtplib.SMTP(s.SMTP_HOST, s.SMTP_PORT, timeout=25)
    try:
        server.ehlo()
        if sec == "starttls":
            server.starttls(context=ctx)
            server.ehlo()
        if s.SMTP_USER:
            server.login(s.SMTP_USER, s.SMTP_PASSWORD)
        server.send_message(msg, to_addrs=to_addrs)
    finally:
        try:
            server.quit()
        except Exception:
            pass


def _build(subject: str, text: str, html_body: str, to_addrs: List[str]) -> EmailMessage:
    addr = parseaddr(settings.SMTP_FROM or settings.SMTP_USER)[1]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{settings.COMPANY_NAME} - Assistentes <{addr}>"
    msg["To"] = f"Administradores <{addr}>"   # os destinatários reais vão em cópia oculta (to_addrs)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    return msg


# ---------- conteúdo ----------
def _names() -> Tuple[Dict[str, str], Dict[str, str]]:
    agents, depts = {}, {}
    try:
        with _conn() as conn:
            agents = {r["slug"]: r["name"] for r in conn.execute("SELECT slug, name FROM agent_configs")}
            depts = {r["slug"]: r["display_name"] for r in conn.execute("SELECT slug, display_name FROM departments")}
    except sqlite3.Error:
        pass
    return agents, depts


def describe(row: sqlite3.Row, agents: Dict[str, str], depts: Dict[str, str]) -> Optional[Dict[str, str]]:
    """Transforma uma linha do admin_audit em um evento legível; None se esse tipo não deve avisar."""
    ev = _EVENTS.get(row["action"])
    if not ev:
        return None
    cat, template = ev
    detail = row["detail"] or ""
    if row["action"] == "base.backup" and not detail.lower().startswith("manual"):
        return None
    target = row["target"] or ""
    name = agents.get(target) or depts.get(target) or target
    text = template.format(name=name, detail=detail, target=target)
    text = re.sub(r"\(\s*\)", "", text)                       # "( )" quando não há detalhe
    text = re.sub(r"\s+([.)])", r"\1", text).strip().rstrip(".").strip()
    return {"cat": cat, "text": text, "ts": _local(row["ts"])}


def render_digest(events: List[Dict[str, str]]) -> Tuple[str, str, str]:
    company = settings.COMPANY_NAME
    n = len(events)
    subject = f"[{company}] {n} {'alteração' if n == 1 else 'alterações'} nos assistentes virtuais"
    base = (settings.PANEL_BASE_URL or "").rstrip("/")
    lines, rows = [], []
    for e in events:
        lines.append(f"- {e['ts']}  {e['text']}")
        link = f"{base}{_LINKS[e['cat']]}" if base else ""
        a = f' <a href="{html.escape(link)}" style="color:#2563eb">abrir</a>' if link else ""
        rows.append(
            f'<tr><td style="padding:6px 12px 6px 0;color:#64748b;white-space:nowrap;vertical-align:top">{html.escape(e["ts"])}</td>'
            f'<td style="padding:6px 0;color:#0f172a">{html.escape(e["text"])}{a}</td></tr>')
    text = (f"{company} - alterações registradas no painel de administração:\n\n" + "\n".join(lines) +
            ("\n\nPainel: " + base + "/admin" if base else "") +
            "\n\nVocê recebe este aviso por ser administrador. Para parar, peça para tirar seu e-mail da lista em /admin/notificacoes.")
    body = (
        '<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#0f172a;max-width:640px">'
        f'<h2 style="font-size:16px;margin:0 0 4px">{html.escape(company)} — alterações nos assistentes virtuais</h2>'
        '<p style="color:#64748b;margin:0 0 14px">Horário de Brasília. Foi isto que mudou no painel de administração:</p>'
        f'<table style="border-collapse:collapse;font-size:14px">{"".join(rows)}</table>'
        + (f'<p style="margin-top:18px"><a href="{html.escape(base)}/admin" style="color:#2563eb">Abrir o painel de administração</a></p>' if base else "")
        + '<p style="color:#94a3b8;font-size:12px;margin-top:22px">Você recebe este aviso por ser administrador. '
          'Para parar, peça para tirar seu e-mail da lista em /admin/notificacoes.</p></div>')
    return subject, text, body


# ---------- envio ----------
def send_test() -> Tuple[bool, str]:
    """Envia um e-mail de teste aos destinatários ativos. Devolve (ok, mensagem)."""
    st = smtp_status()
    if not st["ready"]:
        return False, "Falta configurar no .env do servidor: " + ", ".join(st["missing"]) + "."
    to = active_emails()
    if not to:
        return False, "Cadastre ao menos um destinatário ativo."
    sample = [{"cat": "agentes", "ts": _local(_now_utc()),
               "text": "Este é um e-mail de teste. Se você o recebeu, os avisos de alteração estão funcionando"}]
    subject, text, body = render_digest(sample)
    try:
        _smtp_send(_build("[TESTE] " + subject, text, body, to), to)
    except Exception as e:
        _log("teste", len(to), 0, "erro", f"{type(e).__name__}: {e}")
        return False, f"O envio falhou: {type(e).__name__}: {str(e)[:200]}"
    _log("teste", len(to), 0, "enviado")
    return True, f"E-mail de teste enviado para {len(to)} destinatário(s)."


def tick(now: Optional[float] = None) -> str:
    """Um ciclo: se há alterações a avisar e já passou o tempo de junção, manda o resumo. Devolve o que fez."""
    global _retry_at
    now = now if now is not None else time.time()
    with _lock:
        with _conn() as conn:
            max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM admin_audit").fetchone()[0]
        last = _get("last_audit_id")
        if last is None:
            _set("last_audit_id", str(max_id))
            return "inicializado"
        last = int(last)
        if max_id <= last:
            return "nada novo"

        to = active_emails()
        if not (is_enabled() and smtp_status()["ready"] and to):
            _set("last_audit_id", str(max_id))                      # não acumula histórico para depois
            return "avisos inativos: alterações ignoradas"

        with _conn() as conn:
            rows = conn.execute("SELECT * FROM admin_audit WHERE id>? AND id<=? ORDER BY id", (last, max_id)).fetchall()
        agents, depts = _names()
        cats = set(enabled_categories())
        events = [e for e in (describe(r, agents, depts) for r in rows) if e and e["cat"] in cats]
        if not events:
            _set("last_audit_id", str(max_id))
            return "sem eventos para avisar"

        oldest = None
        for r in rows:
            if describe(r, agents, depts):
                try:
                    oldest = datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
                except ValueError:
                    oldest = now
                break
        if oldest is not None and now - oldest < settings.NOTIFY_DIGEST_SECONDS:
            return "aguardando juntar alterações"
        if now < _retry_at:
            return "aguardando nova tentativa"

        subject, text, body = render_digest(events)
        try:
            _smtp_send(_build(subject, text, body, to), to)
        except Exception as e:
            _retry_at = now + RETRY_SECONDS
            _log("aviso", len(to), len(events), "erro", f"{type(e).__name__}: {e}")
            log.warning("Aviso por e-mail falhou (nova tentativa em %ss): %s", RETRY_SECONDS, e)
            return "erro no envio"
        _set("last_audit_id", str(max_id))
        _log("aviso", len(to), len(events), "enviado")
        return f"enviado ({len(events)} evento(s))"


def _loop() -> None:
    while not _stop.is_set():
        try:
            tick()
        except Exception:
            log.exception("Falha no ciclo de avisos")
        _stop.wait(TICK_SECONDS)


def start() -> None:
    """Cria as tabelas, marca o ponto de partida e liga a thread (uma só por processo)."""
    global _thread
    ensure_tables()
    if _get("last_audit_id") is None:
        with _conn() as conn:
            _set("last_audit_id", str(conn.execute("SELECT COALESCE(MAX(id), 0) FROM admin_audit").fetchone()[0]))
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="notify-digest", daemon=True)
    _thread.start()
