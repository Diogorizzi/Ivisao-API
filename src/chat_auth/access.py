"""
Quem pode falar com qual agente.

Regras:
- acesso total (full_access) e o administrador logado no /admin: todos os agentes, inclusive o Super Admin;
- agente do setor "institucional" (General Assistant): liberado para qualquer usuário logado;
- demais agentes: só se o setor do agente estiver entre os setores marcados para o usuário;
- agente sem setor (Super Admin): só acesso total.
"""
from dataclasses import dataclass, field
from typing import Dict, Iterable, Optional, Set

PUBLIC_DEPARTMENT = "institucional"

# {agent_id: slug do setor ou None}; preenchido em src/app.py depois que os agentes são carregados
AGENT_DEPARTMENTS: Dict[str, Optional[str]] = {}


def register_agents(mapping: Dict[str, Optional[str]]) -> None:
    AGENT_DEPARTMENTS.clear()
    AGENT_DEPARTMENTS.update(mapping)


@dataclass
class Principal:
    """Quem está fazendo a requisição (usuário do chat ou administrador)."""
    username: str
    display_name: str
    full_access: bool = False
    is_admin: bool = False
    must_change_password: bool = False
    slugs: Set[str] = field(default_factory=set)


def can_use(principal: Principal, agent_id: str) -> bool:
    if principal.full_access or principal.is_admin:
        return True
    if agent_id not in AGENT_DEPARTMENTS:
        return False
    dept = AGENT_DEPARTMENTS[agent_id]
    if dept is None:
        return False
    return dept == PUBLIC_DEPARTMENT or dept in principal.slugs


def allowed_agent_ids(principal: Principal) -> Iterable[str]:
    return [a for a in AGENT_DEPARTMENTS if can_use(principal, a)]
