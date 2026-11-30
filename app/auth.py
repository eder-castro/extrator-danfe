"""Login com conta Microsoft (Entra ID / Azure AD) via MSAL – fluxo Authorization Code + PKCE."""
from __future__ import annotations

import logging
import secrets
from functools import lru_cache
from urllib.parse import quote

import msal
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from .config import settings
from .db import SessionLocal, Usuario, agora

log = logging.getLogger("extrator.auth")
router = APIRouter()
templates = Jinja2Templates(directory=str(__import__("pathlib").Path(__file__).parent / "templates"))

AUTHORITY = f"https://login.microsoftonline.com/{settings.azure_tenant_id}"


@lru_cache(maxsize=1)
def _msal_app() -> msal.ConfidentialClientApplication:
    return msal.ConfidentialClientApplication(
        settings.azure_client_id,
        authority=AUTHORITY,
        client_credential=settings.azure_client_secret,
    )


def _dominio_permitido(email: str) -> bool:
    if not settings.allowed_email_domains:
        return True
    return email.lower().rsplit("@", 1)[-1] in settings.allowed_email_domains


def _entrar(request: Request, oid: str, email: str, nome: str) -> None:
    with SessionLocal() as s:
        u = s.scalar(select(Usuario).where(Usuario.oid == oid))
        if u is None:
            u = Usuario(oid=oid, email=email, nome=nome)
            s.add(u)
        else:
            u.email, u.nome, u.ultimo_login = email, nome, agora()
        s.commit()
        request.session.clear()
        request.session["uid"] = u.id
        request.session["csrf"] = secrets.token_urlsafe(24)


def usuario_atual_opcional(request: Request) -> Usuario | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    with SessionLocal() as s:
        return s.get(Usuario, uid)


def usuario_atual(request: Request) -> Usuario:
    u = usuario_atual_opcional(request)
    if u is None:
        raise HTTPException(status_code=401, detail="Sua sessão expirou. Entre novamente.")
    return u


def verificar_csrf(request: Request, usuario: Usuario = Depends(usuario_atual)) -> Usuario:
    """Exige o token CSRF da sessão no cabeçalho X-CSRF-Token em requisições que alteram dados."""
    token = request.headers.get("x-csrf-token", "")
    esperado = request.session.get("csrf", "")
    if not esperado or not secrets.compare_digest(token, esperado):
        raise HTTPException(status_code=403, detail="Requisição inválida. Recarregue a página.")
    return usuario


# ------------------------------------------------------------------ rotas
@router.get("/login", response_class=HTMLResponse)
def pagina_login(request: Request, erro: str = ""):
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "erro": erro,
            "microsoft": settings.microsoft_configured,
            "dev_login": settings.dev_login,
        },
    )


@router.get("/auth/microsoft")
def login_microsoft(request: Request):
    if not settings.microsoft_configured:
        return RedirectResponse("/login?erro=" + quote("Login Microsoft não configurado no servidor."), 303)
    try:
        flow = _msal_app().initiate_auth_code_flow(
            scopes=[], redirect_uri=settings.azure_redirect_uri, prompt="select_account"
        )
    except Exception:  # noqa: BLE001 - tenant inválido, sem rede até a Microsoft etc.
        log.exception("Falha ao iniciar login Microsoft")
        _msal_app.cache_clear()
        return RedirectResponse(
            "/login?erro=" + quote("Não foi possível falar com a Microsoft agora. Tente de novo em instantes."), 303
        )
    request.session["flow"] = {k: v for k, v in flow.items() if k != "auth_uri"}
    return RedirectResponse(flow["auth_uri"], 303)


@router.get("/auth/callback")
def callback_microsoft(request: Request):
    flow = request.session.pop("flow", None)
    if not flow:
        return RedirectResponse("/login?erro=" + quote("O login demorou demais. Tente novamente."), 303)
    try:
        resultado = _msal_app().acquire_token_by_auth_code_flow(flow, dict(request.query_params))
    except Exception:  # noqa: BLE001 - state inválido (CSRF), falha de rede
        log.exception("Falha no retorno do login Microsoft")
        return RedirectResponse("/login?erro=" + quote("Não foi possível validar o login. Tente novamente."), 303)

    if "error" in resultado:
        log.warning("Falha no login Microsoft: %s", resultado.get("error_description"))
        return RedirectResponse("/login?erro=" + quote("A Microsoft recusou o login. Tente novamente."), 303)

    claims = resultado.get("id_token_claims", {})
    email = (claims.get("preferred_username") or claims.get("email") or "").lower()
    oid = claims.get("oid") or claims.get("sub")
    nome = claims.get("name") or email
    if not oid or not email:
        return RedirectResponse("/login?erro=" + quote("Sua conta não informou um e-mail."), 303)
    if not _dominio_permitido(email):
        return RedirectResponse(
            "/login?erro=" + quote(f"A conta {email} não tem permissão de acesso. Use o e-mail da empresa."), 303
        )
    _entrar(request, oid, email, nome)
    return RedirectResponse("/", 303)


@router.post("/auth/dev")
def login_dev(request: Request, nome: str = Form(...), email: str = Form(...)):
    if not settings.dev_login:
        raise HTTPException(404)
    email = email.strip().lower()
    _entrar(request, f"dev:{email}", email, nome.strip() or email)
    return RedirectResponse("/", 303)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    if settings.microsoft_configured:
        base = str(request.base_url).rstrip("/")
        return RedirectResponse(
            f"{AUTHORITY}/oauth2/v2.0/logout?post_logout_redirect_uri={quote(base + '/login')}", 303
        )
    return RedirectResponse("/login", 303)
