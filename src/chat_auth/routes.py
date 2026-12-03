"""API de login do chat: /chat/api/login, /forgot-password, /logout, /me, /password."""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.admin.auth import hash_password, verify_password
from src.agents import store as agent_store
from src.chat_auth import auth, db
from src.chat_auth.access import Principal, allowed_agent_ids

router = APIRouter(prefix="/chat/api", tags=["Chat"])


class LoginIn(BaseModel):
    username: str
    password: str


class PasswordIn(BaseModel):
    current: str
    new: str


class ForgotIn(BaseModel):
    username: str


def _me(p: Principal) -> dict:
    return {
        "username": p.username,
        "display_name": p.display_name,
        "full_access": p.full_access,
        "is_admin": p.is_admin,
        "must_change_password": p.must_change_password,
        "agents": list(allowed_agent_ids(p)),
    }


def _set_cookie(response: JSONResponse, token: str) -> None:
    response.set_cookie(key=auth.COOKIE_NAME, value=token, httponly=True, samesite="lax",
                        max_age=auth.SESSION_TTL, path="/")


@router.post("/login")
async def login(body: LoginIn, request: Request):
    ip = request.client.host if request.client else "?"
    keys = (f"u:{body.username.strip().lower()}", f"ip:{ip}")
    if auth.is_locked(*keys):
        return JSONResponse({"detail": "Muitas tentativas. Aguarde alguns minutos e tente de novo."}, status_code=429)

    user = auth.authenticate(body.username, body.password)
    if not user:
        auth.register_fail(*keys)
        return JSONResponse({"detail": "Usuário ou senha inválidos."}, status_code=401)

    auth.clear_fails(*keys)
    db.touch_login(user.id)
    db.close_password_request(user.id)  # lembrou a senha: o pedido perde o sentido
    principal = Principal(username=user.username, display_name=user.display_name, full_access=user.full_access,
                          must_change_password=user.must_change_password, slugs=set(user.slugs))
    response = JSONResponse(_me(principal))
    _set_cookie(response, auth.create_token(user))
    return response


@router.post("/forgot-password")
async def forgot_password(body: ForgotIn, request: Request):
    """
    Sem login: só registra um pedido para o administrador. Não muda senha nenhuma, e a resposta é a mesma
    exista ou não o login (não revela quem tem conta).
    """
    key = f"reset:{request.client.host if request.client else '?'}"
    if auth.is_locked(key):
        return JSONResponse({"detail": "Muitos pedidos. Aguarde alguns minutos e tente de novo."}, status_code=429)
    username = body.username.strip().lower()
    if not username:
        return JSONResponse({"detail": "Informe o seu login."}, status_code=400)
    auth.register_fail(key)

    user = db.get_by_username(username)
    if user and user.active and db.add_password_request(user.id):
        agent_store.audit("usuario.senha_pedido", user.username)
    return {"detail": "Pedido enviado. Se o login estiver correto, o administrador vai ver o pedido. "
                      "Procure o administrador para receber a senha provisória."}


@router.post("/logout")
async def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return response


@router.get("/me")
async def me(request: Request):
    return _me(request.state.principal)


@router.post("/password")
async def change_password(body: PasswordIn, request: Request):
    principal: Principal = request.state.principal
    user = db.get_by_username(principal.username) if not principal.is_admin else None
    if not user:
        return JSONResponse({"detail": "Esta conta não troca senha por aqui."}, status_code=400)
    if not verify_password(body.current, user.password_hash):
        return JSONResponse({"detail": "A senha atual está incorreta."}, status_code=400)
    problem = auth.password_problem(body.new)
    if problem:
        return JSONResponse({"detail": problem}, status_code=400)
    if body.new == body.current:
        return JSONResponse({"detail": "A nova senha deve ser diferente da atual."}, status_code=400)

    db.set_password(user.id, hash_password(body.new), must_change_password=False)
    user = db.get_by_id(user.id)  # token_version mudou: reemite a sessão desta pessoa
    new_principal = Principal(username=user.username, display_name=user.display_name, full_access=user.full_access,
                              slugs=set(user.slugs))
    response = JSONResponse(_me(new_principal))
    _set_cookie(response, auth.create_token(user))
    return response
