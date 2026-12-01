"""Login com conta Google ou Microsoft (pessoal/Família ou corporativa).

* Microsoft: biblioteca oficial MSAL, fluxo Authorization Code + PKCE.
* Google: OpenID Connect, fluxo Authorization Code + PKCE, com o id_token
  verificado pela assinatura (chaves públicas do Google), audiência, emissor e nonce.

Como as contas são pessoais (Gmail, Outlook, Hotmail…), não dá para liberar
"todo mundo da empresa" pelo domínio: só entra quem estiver em ALLOWED_EMAILS
(ou ADMIN_EMAILS). Sem lista configurada, ninguém entra.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlencode

import httpx
import jwt
import msal
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from .config import settings
from .db import SessionLocal, Usuario, agora

log = logging.getLogger("extrator.auth")
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

MS_AUTHORITY = f"https://login.microsoftonline.com/{settings.azure_tenant_id}"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")


def _erro(msg: str) -> RedirectResponse:
    return RedirectResponse("/login?erro=" + quote(msg), 303)


# ------------------------------------------------------------------ sessão / usuário
def _entrar(request: Request, oid: str, email: str, nome: str) -> RedirectResponse:
    email = email.lower().strip()
    if not settings.email_permitido(email):
        log.warning("Login recusado para %s", email)
        return _erro(
            f"A conta {email} ainda não tem acesso. Peça ao administrador para liberar o seu e-mail."
        )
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
    return RedirectResponse("/", 303)


def usuario_atual_opcional(request: Request) -> Usuario | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    with SessionLocal() as s:
        u = s.get(Usuario, uid)
    # acesso removido da lista depois do login -> derruba a sessão
    if u is not None and not settings.email_permitido(u.email) and not u.oid.startswith("dev:"):
        request.session.clear()
        return None
    return u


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


def admin_atual(usuario: Usuario = Depends(usuario_atual)) -> Usuario:
    if not settings.eh_admin(usuario.email):
        raise HTTPException(403, "Só o administrador pode fazer isso.")
    return usuario


def admin_csrf(usuario: Usuario = Depends(verificar_csrf)) -> Usuario:
    return admin_atual(usuario)


# ------------------------------------------------------------------ tela de login
@router.get("/login", response_class=HTMLResponse)
def pagina_login(request: Request, erro: str = ""):
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "erro": erro,
            "microsoft": settings.microsoft_configured,
            "google": settings.google_configured,
            "dev_login": settings.dev_login,
        },
    )


# ------------------------------------------------------------------ Microsoft
@lru_cache(maxsize=1)
def msal_app() -> msal.ConfidentialClientApplication:
    return msal.ConfidentialClientApplication(
        settings.azure_client_id, authority=MS_AUTHORITY, client_credential=settings.azure_client_secret
    )


def iniciar_fluxo_microsoft(request: Request, scopes: list[str], proposito: str, app=None) -> RedirectResponse:
    """Inicia o login Microsoft. ``proposito``: 'login' ou 'onedrive' (conectar a pasta)."""
    try:
        flow = (app or msal_app()).initiate_auth_code_flow(
            scopes=scopes, redirect_uri=settings.azure_redirect_uri, prompt="select_account"
        )
    except Exception:  # noqa: BLE001 - tenant inválido, sem rede até a Microsoft etc.
        log.exception("Falha ao iniciar login Microsoft")
        msal_app.cache_clear()
        return _erro("Não foi possível falar com a Microsoft agora. Tente de novo em instantes.")
    request.session["ms_flow"] = {k: v for k, v in flow.items() if k != "auth_uri"}
    request.session["ms_proposito"] = proposito
    return RedirectResponse(flow["auth_uri"], 303)


@router.get("/auth/microsoft")
def login_microsoft(request: Request):
    if not settings.microsoft_configured:
        return _erro("Login Microsoft não configurado no servidor.")
    return iniciar_fluxo_microsoft(request, [], "login")


@router.get("/auth/callback")
def callback_microsoft(request: Request):
    flow = request.session.pop("ms_flow", None)
    proposito = request.session.pop("ms_proposito", "login")
    if not flow:
        return _erro("O login demorou demais. Tente novamente.")

    if proposito == "onedrive":
        from . import onedrive  # import tardio: evita ciclo

        return onedrive.concluir_conexao(request, flow)

    try:
        resultado = msal_app().acquire_token_by_auth_code_flow(flow, dict(request.query_params))
    except Exception:  # noqa: BLE001 - state inválido (CSRF), falha de rede
        log.exception("Falha no retorno do login Microsoft")
        return _erro("Não foi possível validar o login. Tente novamente.")
    if "error" in resultado:
        log.warning("Falha no login Microsoft: %s", resultado.get("error_description"))
        return _erro("A Microsoft recusou o login. Tente novamente.")

    claims = resultado.get("id_token_claims", {})
    email = (claims.get("preferred_username") or claims.get("email") or "").lower()
    oid = claims.get("oid") or claims.get("sub")
    if not oid or "@" not in email:
        return _erro("Sua conta Microsoft não informou um e-mail.")
    return _entrar(request, f"ms:{oid}", email, claims.get("name") or email)


# ------------------------------------------------------------------ Google
def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


@lru_cache(maxsize=1)
def _google_jwks() -> jwt.PyJWKClient:
    return jwt.PyJWKClient(GOOGLE_CERTS_URL, cache_keys=True)


def trocar_codigo_google(code: str, verifier: str) -> dict:
    """Troca o código pelo id_token no servidor do Google (separado para facilitar testes)."""
    r = httpx.post(
        GOOGLE_TOKEN_URL,
        data={
            "code": code,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "redirect_uri": settings.google_redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        timeout=20,
    )
    r.raise_for_status()
    return r.json()


def validar_id_token_google(id_token: str) -> dict:
    chave = _google_jwks().get_signing_key_from_jwt(id_token).key
    return jwt.decode(
        id_token, chave, algorithms=["RS256"], audience=settings.google_client_id, issuer=GOOGLE_ISSUERS
    )


@router.get("/auth/google")
def login_google(request: Request):
    if not settings.google_configured:
        return _erro("Login Google não configurado no servidor.")
    verifier, challenge = _pkce()
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    request.session["g_flow"] = {"state": state, "nonce": nonce, "verifier": verifier}
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return RedirectResponse(f"{GOOGLE_AUTH_URL}?{urlencode(params)}", 303)


@router.get("/auth/google/callback")
def callback_google(request: Request, code: str = "", state: str = "", error: str = ""):
    flow = request.session.pop("g_flow", None)
    if error:
        return _erro("O login com Google foi cancelado.")
    if not flow or not code or not secrets.compare_digest(state, flow["state"]):
        return _erro("Não foi possível validar o login. Tente novamente.")
    try:
        tokens = trocar_codigo_google(code, flow["verifier"])
        claims = validar_id_token_google(tokens["id_token"])
    except Exception:  # noqa: BLE001
        log.exception("Falha no login Google")
        return _erro("O Google recusou o login. Tente novamente.")
    if claims.get("nonce") != flow["nonce"]:
        return _erro("Não foi possível validar o login. Tente novamente.")
    if not claims.get("email") or not claims.get("email_verified"):
        return _erro("Sua conta Google não tem um e-mail verificado.")
    return _entrar(request, f"google:{claims['sub']}", claims["email"], claims.get("name") or claims["email"])


# ------------------------------------------------------------------ teste / sair
@router.post("/auth/dev")
def login_dev(request: Request, nome: str = Form(...), email: str = Form(...)):
    if not settings.dev_login:
        raise HTTPException(404)
    email = email.strip().lower()
    with SessionLocal() as s:
        u = s.scalar(select(Usuario).where(Usuario.oid == f"dev:{email}"))
        if u is None:
            u = Usuario(oid=f"dev:{email}", email=email, nome=nome.strip() or email)
            s.add(u)
            s.commit()
        request.session.clear()
        request.session["uid"] = u.id
        request.session["csrf"] = secrets.token_urlsafe(24)
    return RedirectResponse("/", 303)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 303)
