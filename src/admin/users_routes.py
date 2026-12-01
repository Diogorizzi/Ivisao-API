"""
Painel admin: usuários do chat (login, senha provisória e setores permitidos).
Prefixo /admin; precisa ser incluído ANTES do router principal, que tem a rota /{dept}.
"""
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, List
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from src.admin import db as admin_db
from src.admin.auth import hash_password
from src.chat_auth import auth as chat_auth
from src.chat_auth import db as chat_db
from src.chat_auth.access import PUBLIC_DEPARTMENT
from src.config.settings import settings

router = APIRouter(tags=["Admin - Usuários"])
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["company_name"] = settings.COMPANY_NAME

_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")


def _redirect(msg: str = "", err: str = "") -> RedirectResponse:
    q = f"?msg={quote(msg)}" if msg else (f"?err={quote(err)}" if err else "")
    return RedirectResponse(f"/admin/users{q}", status_code=303)


def _valid_slugs(slugs: List[str]) -> List[str]:
    valid = {d.slug for d in admin_db.get_all_departments()} - {PUBLIC_DEPARTMENT}
    return [s for s in slugs if s in valid]


def _local(ts: str) -> str:
    """Horário salvo em UTC -> horário de Brasília (UTC-3, sem horário de verão)."""
    if not ts:
        return "nunca"
    try:
        return (datetime.strptime(ts, "%Y-%m-%d %H:%M:%S") - timedelta(hours=3)).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return ts


@router.get("/users", response_class=HTMLResponse)
async def users_page(request: Request, msg: str = "", err: str = ""):
    departments = [d for d in admin_db.get_all_departments() if d.slug != PUBLIC_DEPARTMENT]
    names = {d.slug: d.display_name for d in departments}
    users = []
    for u in chat_db.list_users():
        users.append({
            "u": u,
            "sector_names": [names.get(s, s) for s in sorted(u.slugs)],
            "last_login": _local(u.last_login),
        })
    return templates.TemplateResponse("users.html", {
        "request": request, "users": users, "departments": departments, "msg": msg, "err": err,
        "min_len": chat_auth.MIN_PASSWORD_LEN,
    })


@router.post("/users")
async def create_user(
    username: Annotated[str, Form()],
    display_name: Annotated[str, Form()],
    password: Annotated[str, Form()],
    full_access: Annotated[str, Form()] = "",
    sectors: Annotated[List[str], Form()] = [],
):
    username = username.strip().lower()
    display_name = display_name.strip()
    if not _USERNAME_RE.match(username):
        return _redirect(err="Login inválido: use 3 a 32 letras minúsculas, números, ponto, hífen ou sublinhado.")
    if not display_name:
        return _redirect(err="Informe o nome da pessoa.")
    problem = chat_auth.password_problem(password)
    if problem:
        return _redirect(err=problem)
    try:
        chat_db.create_user(username, display_name, hash_password(password), bool(full_access),
                            _valid_slugs(sectors), must_change_password=True)
    except sqlite3.IntegrityError:
        return _redirect(err=f"Já existe um usuário com o login “{username}”.")
    return _redirect(msg=f"Usuário “{username}” criado. Ele troca a senha provisória no primeiro acesso.")


@router.post("/users/{user_id}")
async def update_user(
    user_id: str,
    display_name: Annotated[str, Form()],
    full_access: Annotated[str, Form()] = "",
    active: Annotated[str, Form()] = "",
    sectors: Annotated[List[str], Form()] = [],
):
    u = chat_db.get_by_id(user_id)
    if not u:
        return _redirect(err="Usuário não encontrado.")
    if not display_name.strip():
        return _redirect(err="Informe o nome da pessoa.")
    chat_db.update_user(user_id, display_name, bool(full_access), bool(active), _valid_slugs(sectors))
    return _redirect(msg=f"Usuário “{u.username}” atualizado. As sessões abertas dele foram encerradas.")


@router.post("/users/{user_id}/password")
async def reset_password(user_id: str, password: Annotated[str, Form()]):
    u = chat_db.get_by_id(user_id)
    if not u:
        return _redirect(err="Usuário não encontrado.")
    problem = chat_auth.password_problem(password)
    if problem:
        return _redirect(err=problem)
    chat_db.set_password(user_id, hash_password(password), must_change_password=True)
    return _redirect(msg=f"Nova senha provisória definida para “{u.username}”. Ele troca no próximo acesso.")


@router.post("/users/{user_id}/delete")
async def delete_user(user_id: str):
    u = chat_db.get_by_id(user_id)
    if not u:
        return _redirect(err="Usuário não encontrado.")
    chat_db.delete_user(user_id)
    return _redirect(msg=f"Usuário “{u.username}” excluído.")
