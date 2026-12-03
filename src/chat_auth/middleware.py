"""
Porteiro da API: exige login para tudo, e limita o usuário do chat ao que ele pode usar.

- Sem login: só a página do chat, /chat/api/login, o pedido de "esqueci minha senha", /health e a documentação.
- Administrador (cookie do /admin) ou chave da API (Bearer API_SECRET_KEY): acesso a tudo.
- Usuário do chat: só lista agentes, abre e conversa com os agentes que pode usar (rotas abaixo).
  Todo o resto da API do AgentOS (sessões, memórias, base de conhecimento, execuções de outros
  usuários...) fica bloqueado.
"""
import hmac
import json
import os
import re
from typing import Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from src.admin import auth as admin_auth
from src.chat_auth import auth as chat_auth
from src.chat_auth.access import Principal, can_use

_PUBLIC = {"/", "/health", "/chat", "/chat/api/login", "/chat/api/logout", "/chat/api/forgot-password",
           "/docs", "/redoc", "/openapi.json", "/favicon.ico"}
_AGENT_RE = re.compile(r"^/agents/([^/]+)$")
_RUNS_RE = re.compile(r"^/agents/([^/]+)/runs$")


def principal_from_request(request: Request) -> Optional[Principal]:
    token = request.cookies.get(admin_auth.COOKIE_NAME)
    if token and admin_auth.decode_token(token):
        return Principal(username="admin", display_name="Administrador", full_access=True, is_admin=True)

    user = chat_auth.user_from_token(request.cookies.get(chat_auth.COOKIE_NAME))
    if user:
        return Principal(username=user.username, display_name=user.display_name, full_access=user.full_access,
                         must_change_password=user.must_change_password, slugs=set(user.slugs))

    secret = os.getenv("API_SECRET_KEY", "")
    auth = request.headers.get("authorization", "")
    if secret and auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), secret):
        return Principal(username="api", display_name="API", full_access=True, is_admin=True)
    return None


def _deny(status: int, msg: str) -> JSONResponse:
    return JSONResponse({"detail": msg}, status_code=status)


class ChatAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        path = path.rstrip("/") or "/"

        if (request.method == "OPTIONS" or path.startswith("/admin") or path in _PUBLIC
                or path == "/v1/dynamic-run"):  # /v1/dynamic-run tem a própria chave (Bearer)
            return await call_next(request)

        principal = principal_from_request(request)
        if principal is None:
            return _deny(401, "Login necessário.")
        request.state.principal = principal

        if path.startswith("/chat/api/") or principal.is_admin:
            return await call_next(request)

        # --- usuário do chat: só estas rotas ---
        if request.method == "GET" and path == "/agents":
            response = await call_next(request)
            if response.status_code != 200:
                return response
            body = b"".join([chunk async for chunk in response.body_iterator])
            try:
                agents = json.loads(body)
                body = json.dumps([a for a in agents if can_use(principal, a.get("id", ""))],
                                  ensure_ascii=False).encode()
            except (ValueError, AttributeError):
                return _deny(502, "Resposta inesperada ao listar agentes.")
            return Response(content=body, status_code=200, media_type="application/json")

        m = _AGENT_RE.match(path)
        if request.method == "GET" and m:
            if not can_use(principal, m.group(1)):
                return _deny(403, "Você não tem acesso a este assistente.")
            return await call_next(request)

        m = _RUNS_RE.match(path)
        if request.method == "POST" and m:
            if principal.must_change_password:
                return _deny(403, "Troque a senha provisória antes de usar o chat.")
            if not can_use(principal, m.group(1)):
                return _deny(403, "Você não tem acesso a este assistente.")
            return await call_next(request)

        return _deny(403, "Acesso não permitido.")
