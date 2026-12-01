"""
Painel admin: saúde, backups e teste de busca da base de documentos.
Prefixo /admin; incluído ANTES do router principal (que tem a rota /{dept}).
"""
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, List
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from src.admin import db as admin_db
from src.agents import store as agent_store
from src.config.settings import settings
from src.knowledge import safety

router = APIRouter(tags=["Admin - Base"])
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["company_name"] = settings.COMPANY_NAME


def _local(ts):
    if not ts:
        return ""
    try:
        return (datetime.strptime(ts, "%Y-%m-%d %H:%M:%S") - timedelta(hours=3)).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return ts


def _size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


templates.env.filters["local"] = _local
templates.env.filters["size"] = _size


def _redirect(msg: str = "", err: str = "") -> RedirectResponse:
    q = f"?msg={quote(msg)}" if msg else (f"?err={quote(err)}" if err else "")
    return RedirectResponse(f"/admin/base{q}", status_code=303)


@router.get("/base", response_class=HTMLResponse)
async def base_page(request: Request, msg: str = "", err: str = ""):
    report = await run_in_threadpool(safety.integrity_report)
    return templates.TemplateResponse("base.html", {
        "request": request, "report": report, "backups": safety.list_backups(), "msg": msg, "err": err,
        "sectors": [{"slug": d.slug, "name": d.display_name} for d in admin_db.get_all_departments()],
        "audit": agent_store.recent_audit(15, "base"), "auto_keep": safety.AUTO_KEEP,
    })


@router.post("/base/backup")
async def backup_now():
    try:
        bid = await run_in_threadpool(safety.create_backup, "backup manual (todos os setores)", False)
    except Exception as e:
        return _redirect(err=f"O backup não foi feito: {str(e)[:200]}")
    return _redirect(msg=f"Backup {bid} criado.")


@router.post("/base/backup/{bid}/restore")
async def restore_backup(bid: str, slug: Annotated[str, Form()] = ""):
    try:
        r = await run_in_threadpool(safety.restore, bid, slug or None)
    except safety.SafetyError as e:
        return _redirect(err=str(e))
    except Exception as e:
        return _redirect(err=f"A restauração falhou: {str(e)[:200]}. Confira a página de saúde.")
    return _redirect(msg=f"Restaurado: {r['docs']} documento(s) e {r['chunks']} trechos em {r['sectors']} setor(es). "
                         "Um backup do estado anterior foi guardado automaticamente.")


@router.post("/base/backup/{bid}/delete")
async def delete_backup(bid: str):
    try:
        safety.delete_backup(bid)
    except safety.SafetyError as e:
        return _redirect(err=str(e))
    return _redirect(msg="Backup excluído.")


@router.post("/base/fix")
async def fix(kinds: Annotated[List[str], Form()] = []):
    if not kinds:
        return _redirect(err="Marque o que deve ser corrigido.")
    done = await run_in_threadpool(safety.fix_safe, kinds)
    return _redirect(msg=f"Corrigido: {done['orphans']} trecho(s) órfão(s) removido(s) (com backup) e "
                         f"{done['stuck']} indexação(ões) presa(s) marcada(s) como erro; {done['half_swap']} troca(s) de versão concluída(s).")


class SearchIn(BaseModel):
    slug: str
    query: str


@router.post("/base/search")
async def search(body: SearchIn):
    if not body.query.strip():
        return JSONResponse({"detail": "Escreva uma pergunta."}, status_code=400)
    try:
        results = await run_in_threadpool(safety.search_test, body.slug, body.query.strip())
    except safety.SafetyError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"detail": f"A busca falhou: {str(e)[:200]}"}, status_code=500)
    return {"results": results}
