"""
Agentes do banco em produção: validar, testar num agente temporário e publicar sem reiniciar o servidor.

Regra de ouro: a versão que está no ar só é trocada depois que a nova foi construída com sucesso.
Se qualquer passo falhar, nada muda e o agente atual continua respondendo.
"""
import concurrent.futures
import json
import re
import threading
from typing import Any, Dict, List, Optional

from src.agents import store
from src.agents._config import AgentConfig, interpolate_template, load_agents_config, load_company_config
from src.agents._factory import create_agent_from_config
from src.chat_auth.access import AGENT_DEPARTMENTS
from src.admin import db as admin_db

_lock = threading.RLock()
_os = None  # AgentOS, preenchido em init()

ALLOWED_TOOLS = ["DuckDuckGoTools", "SmartPandasTools"]
NAME_RE = re.compile(r"^[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9 -]{2,58}[A-Za-zÀ-ÿ0-9]$")


class ConfigError(Exception):
    """Configuração inválida; a mensagem é para o administrador."""

    def __init__(self, problems: List[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def init(agent_os) -> None:
    global _os
    _os = agent_os


# ---------- semente e carga ----------
def seed_from_yaml() -> int:
    """Primeira subida: importa o agents.yaml como versão 1 de cada agente. Não faz nada se o banco já tem agentes."""
    store.ensure_tables()
    if store.count_agents():
        return 0
    n = 0
    for cfg in load_agents_config():
        d = cfg.model_dump() if hasattr(cfg, "model_dump") else cfg.dict()
        store.create_agent(d, as_published=True, note="Importado do config/agents.yaml")
        n += 1
    store.audit("agentes.importar", "agents.yaml", f"{n} agentes importados")
    return n


def _prepared(config: Dict[str, Any]) -> AgentConfig:
    """Config do banco -> AgentConfig com {{company_name}} etc. já substituídos."""
    company = load_company_config()
    vars_ = {"company_name": company.company_name, "company_description": company.company_description,
             "COMPANY_NAME": company.company_name, "COMPANY_DESCRIPTION": company.company_description}
    cfg = AgentConfig(**config)
    cfg.instructions = [interpolate_template(i, vars_) for i in cfg.instructions]
    return cfg


def build(config: Dict[str, Any], sandbox: bool = False):
    """Constrói o agente (valida modelo, ferramentas, skills). `sandbox` = temporário, sem gravar sessão nem memória."""
    cfg = _prepared(config)
    agent = create_agent_from_config(cfg, sandbox=sandbox)
    agent.id = store.slug_for(cfg.name)  # o Agno só preenche o id ao iniciar; aqui já fica explícito
    return agent


def build_all_published() -> List[Any]:
    """Para a subida do servidor: um agente por configuração publicada e ativa."""
    agents = []
    for cfg in store.active_published_configs():
        agents.append(build(cfg))
        print(f"[OK] Agente carregado: {cfg['name']} (dept: {cfg.get('department') or 'admin'})")
    return agents


# ---------- validação ----------
def validate(config: Dict[str, Any], creating: bool = False) -> List[str]:
    problems: List[str] = []
    name = (config.get("name") or "").strip()
    if not name:
        problems.append("Informe o nome do agente.")
    elif creating and not NAME_RE.match(name):
        problems.append("Nome inválido: use de 4 a 60 letras, números, espaços ou hífen.")
    dept = config.get("department")
    if dept:
        valid = {d.slug for d in admin_db.get_all_departments()}
        if dept not in valid:
            problems.append(f"O setor “{dept}” não existe.")
    instr = [i for i in (config.get("instructions") or []) if str(i).strip()]
    if not instr:
        problems.append("O prompt (instruções) não pode ficar vazio.")
    if sum(len(i) for i in instr) > 30000:
        problems.append("O prompt está grande demais (máximo de 30.000 caracteres).")
    feats = config.get("features") or {}
    n = feats.get("num_documents", 5)
    if not isinstance(n, int) or not (1 <= n <= 20):
        problems.append("Documentos por busca deve ser um número de 1 a 20.")
    h = feats.get("num_history_runs", 10)
    if not isinstance(h, int) or not (0 <= h <= 50):
        problems.append("Mensagens de histórico deve ser um número de 0 a 50.")
    for t in config.get("tools") or []:
        if t.get("name") not in ALLOWED_TOOLS:
            problems.append(f"Ferramenta não permitida: {t.get('name')}.")
    if not problems:
        try:
            _prepared(config)
        except Exception as e:  # modelo do pydantic, skills inexistentes etc.
            problems.append(f"Configuração inválida: {str(e)[:300]}")
    return problems


# ---------- no ar ----------
def _activate(slug: str, agent) -> None:
    """Troca (ou acrescenta) o agente na lista que o servidor consulta a cada conversa."""
    with _lock:
        if agent.db is None and _os.db is not None:
            agent.db = _os.db
        agent.initialize_agent()
        agent.store_events = True
        agent._run_hooks_in_background = _os.run_hooks_in_background
        agents = _os.agents
        for i, a in enumerate(agents):
            if a.id == slug:
                agents[i] = agent  # troca atômica: quem já está conversando termina com a cópia antiga
                break
        else:
            agents.append(agent)


def _deactivate(slug: str) -> None:
    with _lock:
        _os.agents[:] = [a for a in _os.agents if a.id != slug]
        AGENT_DEPARTMENTS.pop(slug, None)


def _register_access(slug: str, config: Dict[str, Any]) -> None:
    AGENT_DEPARTMENTS[slug] = config.get("department")


def publish(slug: str, note: str = "") -> int:
    """Publica o rascunho: valida, constrói, só então grava a versão e troca no ar."""
    ag = store.get_agent(slug)
    if not ag or not ag["draft"]:
        raise ConfigError(["Não há rascunho para publicar."])
    draft = ag["draft"]
    problems = validate(draft)
    if problems:
        raise ConfigError(problems)
    try:
        agent = build(draft)
    except Exception as e:
        raise ConfigError([f"O agente não carregou: {str(e)[:300]}. Nada foi alterado no ar."])
    if agent.id != slug:
        raise ConfigError(["O nome do agente não pode mudar depois de criado."])
    with _lock:
        version = store.publish_version(slug, draft, note)
        _activate(slug, agent)
        _register_access(slug, draft)
    store.audit("agente.publicar", slug, f"versão {version}" + (f" — {note}" if note else ""))
    return version


def rollback(slug: str, version: int) -> int:
    """Volta a uma versão anterior: ela vira uma versão nova (o histórico nunca é apagado)."""
    versions = {v["version"]: v for v in store.list_versions(slug)}
    if version not in versions:
        raise ConfigError(["Versão não encontrada."])
    cfg = versions[version]["config"]
    problems = validate(cfg)
    if problems:
        raise ConfigError(problems)
    try:
        agent = build(cfg)
    except Exception as e:
        raise ConfigError([f"A versão {version} não carregou: {str(e)[:300]}. Nada foi alterado no ar."])
    with _lock:
        new_v = store.publish_version(slug, cfg, f"Voltou para a versão {version}")
        _activate(slug, agent)
        _register_access(slug, cfg)
    store.audit("agente.voltar_versao", slug, f"v{version} -> nova v{new_v}")
    return new_v


def archive(slug: str) -> None:
    store.set_status(slug, "archived")
    _deactivate(slug)
    store.audit("agente.arquivar", slug)


def unarchive(slug: str) -> None:
    ag = store.get_agent(slug)
    if not ag or not ag["published"]:
        raise ConfigError(["Este agente nunca foi publicado; publique o rascunho."])
    try:
        agent = build(ag["published"])
    except Exception as e:
        raise ConfigError([f"O agente não carregou: {str(e)[:300]}."])
    store.set_status(slug, "active")
    with _lock:
        _activate(slug, agent)
        _register_access(slug, ag["published"])
    store.audit("agente.reativar", slug)


# ---------- testes ----------
def _answer(agent, message: str) -> str:
    out = agent.run(message, user_id="teste-admin")
    return (getattr(out, "content", None) or "").strip()


def try_message(config: Dict[str, Any], message: str) -> str:
    problems = validate(config)
    if problems:
        raise ConfigError(problems)
    return _answer(build(config, sandbox=True), message)


def _judge(answer: str, must: List[str], must_not: List[str]) -> List[str]:
    low = answer.lower()
    fails = []
    if not answer:
        fails.append("resposta vazia")
    fails += [f"faltou: “{s}”" for s in must if s.strip() and s.lower() not in low]
    fails += [f"não devia conter: “{s}”" for s in must_not if s.strip() and s.lower() in low]
    return fails


def run_tests(config: Dict[str, Any], tests: List[Dict[str, Any]]) -> Dict[str, Any]:
    problems = validate(config)
    if problems:
        raise ConfigError(problems)
    agent = build(config, sandbox=True)

    def one(t):
        try:
            ans = _answer(agent.deep_copy(), t["question"])
        except Exception as e:
            ans = ""
            return {"question": t["question"], "answer": "", "fails": [f"erro ao responder: {str(e)[:150]}"]}
        return {"question": t["question"], "answer": ans, "fails": _judge(ans, t["must_include"], t["must_not_include"])}

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        results = list(ex.map(one, tests))
    failed = sum(1 for r in results if r["fails"])
    return {"total": len(results), "failed": failed, "passed": len(results) - failed, "results": results,
            "at": store._now()}
