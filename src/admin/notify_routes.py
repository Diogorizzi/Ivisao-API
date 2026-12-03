"""
Painel admin: avisos por e-mail aos administradores (quem recebe, o que avisa, teste de envio).
Prefixo /admin; incluído ANTES do router principal (que tem a rota /{dept}).
A conexão SMTP (servidor, usuário, senha) fica no .env do servidor; aqui só se vê se está completa.
"""
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, List
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from src.agents import store as agent_store
from src.config.settings import settings
from src.notify import service as notify

router = APIRouter(tags=["Admin - Avisos"])
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["company_name"] = settings.COMPANY_NAME


def _local(ts):
    try:
        return (datetime.strptime(ts, "%Y-%m-%d %H:%M:%S") - timedelta(hours=3)).strftime("%d/%m/%Y %H:%M")
    except (ValueError, TypeError):
        return ts or ""


templates.env.filters["local"] = _local


def _redirect(msg: str = "", err: str = "") -> RedirectResponse:
    q = f"?msg={quote(msg)}" if msg else (f"?err={quote(err)}" if err else "")
    return RedirectResponse(f"/admin/notificacoes{q}", status_code=303)


@router.get("/notificacoes", response_class=HTMLResponse)
async def notify_page(request: Request, msg: str = "", err: str = ""):
    notify.ensure_tables()
    return templates.TemplateResponse("notificacoes.html", {
        "request": request, "msg": msg, "err": err,
        "smtp": notify.smtp_status(), "enabled": notify.is_enabled(),
        "categories": notify.CATEGORIES, "selected": set(notify.enabled_categories()),
        "recipients": notify.list_recipients(), "log": notify.recent_log(15),
        "digest_seconds": settings.NOTIFY_DIGEST_SECONDS,
    })


@router.post("/notificacoes/config")
async def save_config(enabled: Annotated[str, Form()] = "", categories: Annotated[List[str], Form()] = []):
    notify.save_config(bool(enabled), categories)
    agent_store.audit("avisos.config", "e-mail", ("ligado" if enabled else "desligado") + f", {len(categories)} categoria(s)")
    return _redirect(msg="Configuração dos avisos salva.")


@router.post("/notificacoes/destinatarios")
async def add_recipient(email: Annotated[str, Form()], name: Annotated[str, Form()] = ""):
    problem = notify.add_recipient(email, name)
    if problem:
        return _redirect(err=problem)
    agent_store.audit("avisos.destinatario_add", email.strip().lower())
    return _redirect(msg=f"{email.strip().lower()} adicionado à lista de avisos.")


@router.post("/notificacoes/destinatarios/{rid}/alternar")
async def toggle_recipient(rid: int, active: Annotated[str, Form()] = ""):
    notify.set_recipient_active(rid, active == "1")
    return _redirect(msg="Destinatário " + ("ativado." if active == "1" else "pausado."))


@router.post("/notificacoes/destinatarios/{rid}/excluir")
async def delete_recipient(rid: int):
    notify.delete_recipient(rid)
    agent_store.audit("avisos.destinatario_remover", str(rid))
    return _redirect(msg="Destinatário removido.")


@router.post("/notificacoes/teste")
async def send_test():
    ok, text = await run_in_threadpool(notify.send_test)
    return _redirect(msg=text) if ok else _redirect(err=text)
