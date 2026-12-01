"""
Painel admin: agentes (criar, editar em rascunho, testar, publicar sem reiniciar, voltar versão).
Prefixo /admin; incluído ANTES do router principal (que tem a rota /{dept}).
"""
import copy
import difflib
import re
import sqlite3
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from src.admin import db as admin_db
from src.agents import runtime, store
from src.config.settings import settings

router = APIRouter(tags=["Admin - Agentes"])
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["company_name"] = settings.COMPANY_NAME

DEFAULT_FEATURES = {"memory": True, "rag": True, "web_search": False, "add_datetime": True, "add_history": True,
                    "num_history_runs": 15, "num_documents": 8, "markdown": True, "debug_mode": False}


def _local(ts: Optional[str]) -> str:
    from datetime import datetime, timedelta
    if not ts:
        return ""
    try:
        return (datetime.strptime(ts, "%Y-%m-%d %H:%M:%S") - timedelta(hours=3)).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return ts


templates.env.filters["local"] = _local


def _redirect(slug: str = "", msg: str = "", err: str = "") -> RedirectResponse:
    base = f"/admin/agents/{quote(slug)}" if slug else "/admin/agents"
    q = f"?msg={quote(msg)}" if msg else (f"?err={quote(err)}" if err else "")
    return RedirectResponse(base + q, status_code=303)


def _departments() -> List[Dict[str, str]]:
    return [{"slug": d.slug, "name": d.display_name} for d in admin_db.get_all_departments()]


def _split_paragraphs(text: str) -> List[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if p.strip()]


def _lines(text: str) -> List[str]:
    return [l.strip() for l in text.replace("\r\n", "\n").split("\n") if l.strip()]


def _config_lines(cfg: Dict[str, Any]) -> List[str]:
    """Texto da configuração, uma ideia por linha, para comparar versões."""
    f = cfg.get("features", {})
    out = [f"Descrição: {cfg.get('description', '')}", f"Setor: {cfg.get('department') or '(todos — acesso total)'}",
           f"Modelo: {cfg.get('model') or '(padrão)'}",
           f"Consulta a base de documentos: {'sim' if f.get('rag') else 'não'}; documentos por busca: {f.get('num_documents')}",
           f"Histórico: {f.get('num_history_runs')} mensagens; memória: {'sim' if f.get('memory') else 'não'}; "
           f"busca na web: {'sim' if f.get('web_search') else 'não'}",
           "Ferramentas: " + (", ".join(t.get("name", "") for t in cfg.get("tools", [])) or "nenhuma"), "— Prompt —"]
    for ins in cfg.get("instructions", []):
        out.extend(s for s in re.split(r"(?<=[.;:!?])\s+", ins) if s.strip())
    return out


def _diff(old: Optional[Dict[str, Any]], new: Dict[str, Any]) -> List[Dict[str, str]]:
    a = _config_lines(old) if old else []
    b = _config_lines(new)
    rows = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        rows += [{"k": "del", "t": x} for x in a[i1:i2]] + [{"k": "add", "t": x} for x in b[j1:j2]]
    return rows


def _config_from_form(base: Dict[str, Any], form: Dict[str, Any]) -> Dict[str, Any]:
    cfg = copy.deepcopy(base)
    cfg["description"] = form["description"].strip()
    cfg["department"] = form["department"] or None
    cfg["model"] = form["model"].strip() or cfg.get("model")
    cfg["instructions"] = _split_paragraphs(form["instructions"])
    feats = {**DEFAULT_FEATURES, **cfg.get("features", {})}
    feats["rag"] = bool(form["rag"])
    feats["memory"] = bool(form["memory"])
    feats["web_search"] = bool(form["web_search"])
    try:
        feats["num_documents"] = int(form["num_documents"])
        feats["num_history_runs"] = int(form["num_history_runs"])
    except ValueError:
        feats["num_documents"] = feats["num_history_runs"] = -1  # a validação recusa com mensagem clara
    cfg["features"] = feats
    cfg["tools"] = [{"name": t, "kwargs": {}} for t in form["tools"] if t in runtime.ALLOWED_TOOLS]
    return cfg


def _page_agent(slug: str) -> Optional[Dict[str, Any]]:
    ag = store.get_agent(slug)
    if not ag:
        return None
    versions = store.list_versions(slug)
    for i, v in enumerate(versions):
        prev = versions[i + 1]["config"] if i + 1 < len(versions) else None
        v["diff"] = _diff(prev, v["config"])
    ag["versions"] = versions
    working = ag["draft"] or ag["published"] or {}
    ag["working"] = working
    ag["instructions_text"] = "\n\n".join(working.get("instructions", []))
    ag["draft_diff"] = _diff(ag["published"], ag["draft"]) if ag["draft"] and ag["published"] else []
    ag["tests"] = store.list_tests(slug)
    return ag


# ---------- páginas ----------
@router.get("/agents", response_class=HTMLResponse)
async def agents_list(request: Request, msg: str = "", err: str = ""):
    return templates.TemplateResponse("agents.html", {
        "request": request, "agents": store.list_agents(), "msg": msg, "err": err,
        "dept_names": {d["slug"]: d["name"] for d in _departments()},
        "audit": store.recent_audit(12, "agente"),
    })


@router.get("/agents/new", response_class=HTMLResponse)
async def agent_new_page(request: Request, err: str = ""):
    return templates.TemplateResponse("agent_new.html", {
        "request": request, "departments": _departments(), "agents": store.list_agents(), "err": err})


@router.post("/agents/new")
async def agent_create(
    name: Annotated[str, Form()],
    department: Annotated[str, Form()] = "",
    copy_from: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
):
    name = re.sub(r"\s+", " ", name).strip()
    if copy_from:
        src = store.get_agent(copy_from)
        base = copy.deepcopy((src or {}).get("published") or (src or {}).get("draft") or {})
    else:
        base = {}
    cfg = {
        "name": name, "department": department or base.get("department"),
        "description": description.strip() or base.get("description", ""),
        "model": base.get("model") or "openrouter:deepseek/deepseek-v4.1-flash",
        "features": {**DEFAULT_FEATURES, **base.get("features", {})}, "tools": base.get("tools", []),
        "skills": base.get("skills", []), "mcps": base.get("mcps", []),
        "instructions": base.get("instructions") or [
            "Você é o assistente do setor responsável do {{company_name}}.",
            "REGRA DE OURO: antes de responder, use search_knowledge, com 2 ou 3 buscas de termos diferentes. "
            "Nunca responda de memória.",
            "Se não encontrar a informação, diga que não encontrou na base do setor e oriente a confirmar com o responsável.",
        ],
    }
    if department:
        cfg["department"] = department
    problems = runtime.validate(cfg, creating=True)
    if store.get_agent(store.slug_for(name)):
        problems.insert(0, "Já existe um agente com esse nome.")
    if problems:
        return RedirectResponse("/admin/agents/new?err=" + quote(" ".join(problems)), status_code=303)
    slug = store.create_agent(cfg)
    store.audit("agente.criar", slug, f"setor: {cfg.get('department')}")
    return _redirect(slug, msg="Agente criado como rascunho. Ajuste o prompt, rode os testes e publique.")


@router.get("/agents/{slug}", response_class=HTMLResponse)
async def agent_edit_page(request: Request, slug: str, msg: str = "", err: str = ""):
    ag = _page_agent(slug)
    if not ag:
        return _redirect(err="Agente não encontrado.")
    return templates.TemplateResponse("agent_edit.html", {
        "request": request, "a": ag, "departments": _departments(), "tools": runtime.ALLOWED_TOOLS,
        "msg": msg, "err": err, "audit": [r for r in store.recent_audit(40, "agente") if r["target"] == slug][:10],
        "model_options": sorted({(c or {}).get("model") for c in store.active_published_configs() if c.get("model")}),
    })


# ---------- ações ----------
@router.post("/agents/{slug}/draft")
async def save_draft(
    slug: str,
    description: Annotated[str, Form()] = "",
    department: Annotated[str, Form()] = "",
    model: Annotated[str, Form()] = "",
    instructions: Annotated[str, Form()] = "",
    num_documents: Annotated[str, Form()] = "8",
    num_history_runs: Annotated[str, Form()] = "15",
    rag: Annotated[str, Form()] = "",
    memory: Annotated[str, Form()] = "",
    web_search: Annotated[str, Form()] = "",
    tools: Annotated[List[str], Form()] = [],
):
    ag = store.get_agent(slug)
    if not ag:
        return _redirect(err="Agente não encontrado.")
    base = ag["draft"] or ag["published"]
    cfg = _config_from_form(base, {"description": description, "department": department, "model": model,
                                   "instructions": instructions, "num_documents": num_documents,
                                   "num_history_runs": num_history_runs, "rag": rag, "memory": memory,
                                   "web_search": web_search, "tools": tools})
    problems = runtime.validate(cfg)
    if problems:
        return _redirect(slug, err="Rascunho não salvo: " + " ".join(problems))
    store.save_draft(slug, cfg)
    store.audit("agente.rascunho", slug)
    return _redirect(slug, msg="Rascunho salvo. Ele ainda não está no ar: rode os testes e publique.")


@router.post("/agents/{slug}/discard")
async def discard(slug: str):
    store.discard_draft(slug)
    store.audit("agente.descartar_rascunho", slug)
    return _redirect(slug, msg="Rascunho descartado. Voltou ao que está no ar.")


@router.post("/agents/{slug}/tests")
async def add_test(slug: str, question: Annotated[str, Form()], must_include: Annotated[str, Form()] = "",
                   must_not_include: Annotated[str, Form()] = ""):
    if not question.strip():
        return _redirect(slug, err="Escreva a pergunta do teste.")
    store.add_test(slug, question, _lines(must_include), _lines(must_not_include))
    return _redirect(slug, msg="Pergunta-teste adicionada.")


@router.post("/agents/{slug}/tests/{test_id}/delete")
async def del_test(slug: str, test_id: int):
    store.delete_test(slug, test_id)
    return _redirect(slug, msg="Pergunta-teste removida.")


class TryIn(BaseModel):
    message: str


@router.post("/agents/{slug}/try")
async def try_draft(slug: str, body: TryIn):
    ag = store.get_agent(slug)
    if not ag or not (ag["draft"] or ag["published"]):
        return JSONResponse({"detail": "Agente não encontrado."}, status_code=404)
    try:
        answer = await run_in_threadpool(runtime.try_message, ag["draft"] or ag["published"], body.message)
    except runtime.ConfigError as e:
        return JSONResponse({"detail": " ".join(e.problems)}, status_code=400)
    except Exception as e:
        return JSONResponse({"detail": f"Erro ao testar: {str(e)[:300]}"}, status_code=500)
    return {"answer": answer or "(resposta vazia)"}


@router.post("/agents/{slug}/run-tests")
async def run_tests(slug: str):
    ag = store.get_agent(slug)
    if not ag or not ag["draft"]:
        return JSONResponse({"detail": "Salve um rascunho antes de rodar os testes."}, status_code=400)
    tests = store.list_tests(slug)
    if not tests:
        return JSONResponse({"detail": "Cadastre pelo menos uma pergunta-teste."}, status_code=400)
    try:
        result = await run_in_threadpool(runtime.run_tests, ag["draft"], tests)
    except runtime.ConfigError as e:
        return JSONResponse({"detail": " ".join(e.problems)}, status_code=400)
    except Exception as e:
        return JSONResponse({"detail": f"Erro ao rodar os testes: {str(e)[:300]}"}, status_code=500)
    store.save_draft_test(slug, result)
    store.audit("agente.testes", slug, f"{result['passed']}/{result['total']} passaram")
    return result


@router.post("/agents/{slug}/publish")
async def publish(slug: str, note: Annotated[str, Form()] = "", force: Annotated[str, Form()] = ""):
    ag = store.get_agent(slug)
    if not ag or not ag["draft"]:
        return _redirect(slug, err="Não há rascunho para publicar.")
    tests = store.list_tests(slug)
    dt = ag["draft_test"]
    if tests and not force:
        if not dt:
            return _redirect(slug, err="Rode os testes antes de publicar (ou marque “Publicar mesmo assim”).")
        if dt["failed"]:
            return _redirect(slug, err=f"{dt['failed']} teste(s) falharam. Corrija ou marque “Publicar mesmo assim”.")
    try:
        version = await run_in_threadpool(runtime.publish, slug, note.strip())
    except runtime.ConfigError as e:
        return _redirect(slug, err="Não publicado. " + " ".join(e.problems))
    suffix = " (publicado mesmo com teste pendente ou com falha)" if force and tests and (not dt or dt["failed"]) else ""
    return _redirect(slug, msg=f"Versão {version} no ar{suffix}. As próximas conversas já usam o prompt novo.")


@router.post("/agents/{slug}/rollback/{version}")
async def rollback(slug: str, version: int):
    try:
        new_v = await run_in_threadpool(runtime.rollback, slug, version)
    except runtime.ConfigError as e:
        return _redirect(slug, err="Não voltou. " + " ".join(e.problems))
    return _redirect(slug, msg=f"Voltou ao conteúdo da versão {version}; agora no ar como versão {new_v}.")


@router.post("/agents/{slug}/archive")
async def archive(slug: str):
    runtime.archive(slug)
    return _redirect(slug, msg="Agente arquivado: saiu do ar e some do chat. O histórico foi mantido.")


@router.post("/agents/{slug}/unarchive")
async def unarchive(slug: str):
    try:
        await run_in_threadpool(runtime.unarchive, slug)
    except runtime.ConfigError as e:
        return _redirect(slug, err=" ".join(e.problems))
    return _redirect(slug, msg="Agente reativado e de volta no chat.")
