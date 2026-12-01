"""
Sessão do chat: JWT em cookie httponly, senha com bcrypt, limite de tentativas de login.
"""
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from jose import JWTError, jwt

from src.admin.auth import _secret_key, hash_password, verify_password
from src.chat_auth import db

COOKIE_NAME = "chat_session"
ALGORITHM = "HS256"
SESSION_TTL = int(os.getenv("CHAT_SESSION_TTL", "43200"))  # 12h
MIN_PASSWORD_LEN = 8

MAX_FAILS = 5
WINDOW_SECONDS = 600
_fails: Dict[str, List[float]] = {}

# bcrypt de uma senha qualquer: usado quando o login não existe, para que o tempo de resposta
# não revele se o usuário existe
_DUMMY_HASH = hash_password("senha-qualquer-para-igualar-o-tempo")


def password_problem(password: str) -> Optional[str]:
    if len(password) < MIN_PASSWORD_LEN:
        return f"A senha deve ter pelo menos {MIN_PASSWORD_LEN} caracteres."
    if password.strip() != password:
        return "A senha não pode começar nem terminar com espaço."
    return None


def _recent(key: str) -> List[float]:
    now = time.time()
    lst = [t for t in _fails.get(key, []) if now - t < WINDOW_SECONDS]
    _fails[key] = lst
    return lst


def is_locked(*keys: str) -> bool:
    return any(len(_recent(k)) >= MAX_FAILS for k in keys)


def register_fail(*keys: str) -> None:
    for k in keys:
        _recent(k).append(time.time())


def clear_fails(*keys: str) -> None:
    for k in keys:
        _fails.pop(k, None)


def authenticate(username: str, password: str) -> Optional[db.ChatUser]:
    """Devolve o usuário se login e senha conferem e a conta está ativa."""
    user = db.get_by_username(username)
    ok = verify_password(password, user.password_hash if user else _DUMMY_HASH)
    if user and ok and user.active:
        return user
    return None


def create_token(user: db.ChatUser) -> str:
    exp = datetime.now(timezone.utc) + timedelta(seconds=SESSION_TTL)
    return jwt.encode({"sub": user.id, "ver": user.token_version, "typ": "chat", "exp": exp},
                      _secret_key(), algorithm=ALGORITHM)


def user_from_token(token: Optional[str]) -> Optional[db.ChatUser]:
    """Usuário da sessão, ou None se o token é inválido, expirou, a conta foi desativada ou a senha mudou."""
    if not token:
        return None
    try:
        payload = jwt.decode(token, _secret_key(), algorithms=[ALGORITHM])
    except JWTError:
        return None
    if payload.get("typ") != "chat":
        return None
    user = db.get_by_id(payload.get("sub", ""))
    if not user or not user.active or user.token_version != payload.get("ver"):
        return None
    return user
