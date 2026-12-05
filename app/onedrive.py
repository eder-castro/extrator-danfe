"""Integração com o OneDrive (Microsoft Graph).

Como as contas são pessoais (Microsoft Família), não existe acesso de "aplicativo"
ao OneDrive de alguém: o administrador conecta UMA VEZ a conta Microsoft dona
(ou com acesso) da pasta "Rede Lotus". O app guarda o token de renovação,
criptografado no banco, e passa a ler/gravar em nome dessa conta, inclusive
quando ninguém está usando o sistema (leitura automática).

A pasta pode estar no OneDrive da própria conta ou ser uma pasta COMPARTILHADA
que foi adicionada em "Meus arquivos" (atalho): os dois casos são resolvidos.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from urllib.parse import quote

import httpx
import msal
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Request
from fastapi.responses import RedirectResponse

from .config import settings
from .db import Usuario, SessionLocal, agora, apagar_config, gravar_config, ler_config

log = logging.getLogger("extrator.onedrive")

GRAPH = "https://graph.microsoft.com/v1.0"
ESCOPOS = ["Files.ReadWrite"]
LIMITE_UPLOAD_SIMPLES = 4 * 1024 * 1024
TAMANHO_BLOCO = 320 * 1024 * 16  # 5 MiB, múltiplo de 320 KiB como a Graph exige


def _dormir(segundos: float) -> None:  # isolado para os testes não esperarem de verdade
    time.sleep(segundos)


class ErroOneDrive(Exception):
    """Erro com mensagem amigável."""


class NaoConectado(ErroOneDrive):
    pass


class PastaNaoEncontrada(ErroOneDrive):
    pass


class ArquivoEmUso(ErroOneDrive):
    pass


# ------------------------------------------------------------------ token (criptografado)
_lock_token = threading.Lock()


def _fernet() -> Fernet:
    chave = hashlib.sha256(("onedrive-token:" + settings.secret_key).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(chave))


def _app_com_cache(vazio: bool = False) -> tuple[msal.ConfidentialClientApplication, msal.SerializableTokenCache]:
    from .auth import MS_AUTHORITY

    cache = msal.SerializableTokenCache()
    if not vazio:
        cifrado = ler_config("onedrive_token")
        if cifrado:
            try:
                cache.deserialize(_fernet().decrypt(cifrado.encode()).decode())
            except InvalidToken:
                log.warning("Token do OneDrive ilegível (SECRET_KEY mudou?). Conecte de novo.")
    app = msal.ConfidentialClientApplication(
        settings.azure_client_id,
        authority=MS_AUTHORITY,
        client_credential=settings.azure_client_secret,
        token_cache=cache,
    )
    return app, cache


def _salvar_cache(cache: msal.SerializableTokenCache) -> None:
    if cache.has_state_changed:
        gravar_config(onedrive_token=_fernet().encrypt(cache.serialize().encode()).decode())


def conectado() -> bool:
    return bool(ler_config("onedrive_token"))


def obter_token() -> str:
    with _lock_token:
        if not conectado():
            raise NaoConectado("O OneDrive ainda não foi conectado. Peça ao administrador para conectar.")
        app, cache = _app_com_cache()
        contas = app.get_accounts()
        resultado = app.acquire_token_silent(ESCOPOS, account=contas[0]) if contas else None
        _salvar_cache(cache)
        if not resultado or "access_token" not in resultado:
            raise NaoConectado(
                "A conexão com o OneDrive expirou ou foi revogada. Peça ao administrador para conectar de novo."
            )
        return resultado["access_token"]


def iniciar_conexao(request: Request) -> RedirectResponse:
    from .auth import iniciar_fluxo_microsoft

    app, _ = _app_com_cache(vazio=True)
    return iniciar_fluxo_microsoft(request, ESCOPOS, "onedrive", app=app)


def concluir_conexao(request: Request, flow: dict) -> RedirectResponse:
    """Retorno do login Microsoft quando o administrador clica em 'Conectar OneDrive'."""
    def voltar(msg: str, ok: bool = False) -> RedirectResponse:
        return RedirectResponse(("/?onedrive_ok=" if ok else "/?onedrive_erro=") + quote(msg), 303)

    uid = request.session.get("uid")
    with SessionLocal() as s:
        admin = s.get(Usuario, uid) if uid else None
    if admin is None or not settings.eh_admin(admin.email):
        return voltar("Só o administrador pode conectar o OneDrive.")

    app, cache = _app_com_cache(vazio=True)
    try:
        resultado = app.acquire_token_by_auth_code_flow(flow, dict(request.query_params))
    except Exception:  # noqa: BLE001
        log.exception("Falha ao conectar OneDrive")
        return voltar("Não foi possível validar a conexão. Tente novamente.")
    if "error" in resultado:
        log.warning("OneDrive recusado: %s", resultado.get("error_description"))
        return voltar("A Microsoft não autorizou o acesso ao OneDrive.")

    conta = (resultado.get("id_token_claims") or {}).get("preferred_username", "")
    token = resultado["access_token"]
    try:
        g = Graph(token_provider=lambda: token)
        g.resolver_pasta(settings.onedrive_pasta_notas)
    except ErroOneDrive as exc:
        return voltar(f"Conta {conta} conectada, mas: {exc}")

    with _lock_token:
        _salvar_cache(cache)
    gravar_config(
        onedrive_conta=conta,
        onedrive_conectado_por=str(admin.id),
        onedrive_conectado_em=agora().isoformat(),
    )
    from . import planilha

    planilha.marcar_suja()
    return voltar(f"OneDrive conectado ({conta}).", ok=True)


def desconectar() -> None:
    with _lock_token:
        apagar_config("onedrive_token", "onedrive_conta", "onedrive_conectado_por", "onedrive_conectado_em")


# ------------------------------------------------------------------ cliente Graph
@dataclass
class ItemRemoto:
    drive_id: str
    item_id: str
    nome: str
    caminho: str
    ctag: str
    tamanho: int


class Graph:
    def __init__(self, token_provider: Callable[[], str] = obter_token, transport: httpx.BaseTransport | None = None):
        self._token = token_provider
        self._http = httpx.Client(timeout=120, follow_redirects=True, transport=transport)

    # -------- requisição com novas tentativas
    def _req(self, metodo: str, url: str, autenticar: bool = True, **kw) -> httpx.Response:
        if not url.startswith("http"):
            url = GRAPH + url
        espera = 1.0
        for tentativa in range(6):
            headers = dict(kw.pop("headers", {}) or {})
            if autenticar:
                headers["Authorization"] = f"Bearer {self._token()}"
            try:
                r = self._http.request(metodo, url, headers=headers, **kw)
            except httpx.TransportError:
                if tentativa == 5:
                    raise ErroOneDrive("Sem conexão com o OneDrive. Tente novamente em instantes.") from None
                _dormir(espera)
                espera *= 2
                kw["headers"] = headers
                continue
            # 429/503: a Microsoft pede para esperar (limite de requisições)
            if r.status_code in (429, 500, 502, 503, 504) and tentativa < 5:
                _dormir(min(float(r.headers.get("Retry-After", espera)), 60))
                espera *= 2
                kw["headers"] = headers
                continue
            if r.status_code == 401:
                raise NaoConectado("A conexão com o OneDrive expirou. Peça ao administrador para conectar de novo.")
            if r.status_code == 423:
                raise ArquivoEmUso("O arquivo está em uso (aberto ou bloqueado) no OneDrive.")
            return r
        return r

    def _json(self, metodo: str, url: str, **kw) -> dict:
        r = self._req(metodo, url, **kw)
        if r.status_code >= 400:
            raise ErroOneDrive(f"O OneDrive respondeu com erro {r.status_code}.")
        return r.json()

    def _filhos(self, drive_id: str, item_id: str) -> Iterator[dict]:
        url = f"/drives/{drive_id}/items/{item_id}/children?$top=200&$select=id,name,folder,file,remoteItem,cTag,size"
        while url:
            dados = self._json("GET", url)
            yield from dados.get("value", [])
            url = dados.get("@odata.nextLink")

    # -------- pastas
    def raiz(self) -> tuple[str, str]:
        drive = self._json("GET", "/me/drive?$select=id")
        raiz = self._json("GET", "/me/drive/root?$select=id")
        return drive["id"], raiz["id"]

    def _entrar_em(self, drive_id: str, item_id: str, nome: str, prefixo: str) -> tuple[str, str]:
        for filho in self._filhos(drive_id, item_id):
            if filho["name"].casefold() != nome.casefold():
                continue
            remoto = filho.get("remoteItem")
            if remoto:  # atalho para pasta compartilhada
                return remoto["parentReference"]["driveId"], remoto["id"]
            if "folder" in filho:
                return drive_id, filho["id"]
        onde = f"“{prefixo}”" if prefixo else "“Meus arquivos”"
        raise PastaNaoEncontrada(
            f"Não encontramos a pasta “{nome}” dentro de {onde} no OneDrive conectado. "
            "Se a pasta foi compartilhada com você, abra-a no OneDrive e clique em “Adicionar a Meus arquivos”."
        )

    def resolver_pasta(self, caminho: str) -> tuple[str, str]:
        drive_id, item_id = self.raiz()
        feito: list[str] = []
        for parte in [p for p in caminho.split("/") if p]:
            drive_id, item_id = self._entrar_em(drive_id, item_id, parte, "/".join(feito))
            feito.append(parte)
        return drive_id, item_id

    def garantir_subpasta(self, drive_id: str, pai_id: str, nome: str) -> str:
        for filho in self._filhos(drive_id, pai_id):
            if filho["name"].casefold() == nome.casefold() and "folder" in filho:
                return filho["id"]
        r = self._req(
            "POST",
            f"/drives/{drive_id}/items/{pai_id}/children",
            json={"name": nome, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"},
        )
        if r.status_code == 409:  # alguém criou ao mesmo tempo
            return self.garantir_subpasta(drive_id, pai_id, nome)
        if r.status_code >= 400:
            raise ErroOneDrive(f"Não foi possível criar a pasta “{nome}” no OneDrive.")
        return r.json()["id"]

    # -------- arquivos
    def listar_arquivos(self, drive_id: str, pasta_id: str, prefixo: str = "") -> Iterator[ItemRemoto]:
        """Todos os arquivos da pasta e subpastas."""
        for filho in self._filhos(drive_id, pasta_id):
            caminho = f"{prefixo}/{filho['name']}" if prefixo else filho["name"]
            remoto = filho.get("remoteItem")
            if "folder" in filho or (remoto and "folder" in remoto):
                d, i = (remoto["parentReference"]["driveId"], remoto["id"]) if remoto else (drive_id, filho["id"])
                yield from self.listar_arquivos(d, i, caminho)
            elif "file" in filho:
                yield ItemRemoto(drive_id, filho["id"], filho["name"], caminho, filho.get("cTag", ""), filho.get("size", 0))

    def baixar(self, drive_id: str, item_id: str, limite: int) -> bytes:
        r = self._req("GET", f"/drives/{drive_id}/items/{item_id}/content")
        if r.status_code == 404:
            raise ErroOneDrive("O arquivo não existe mais no OneDrive (foi apagado ou movido).")
        if r.status_code >= 400:
            raise ErroOneDrive(f"Não foi possível baixar o arquivo do OneDrive (erro {r.status_code}).")
        if len(r.content) > limite:
            raise ErroOneDrive(f"Arquivo maior que {limite // (1024 * 1024)} MB.")
        return r.content

    def enviar(self, drive_id: str, pasta_id: str, nome: str, conteudo: bytes, conflito: str = "replace") -> dict:
        """Envia um arquivo. ``conflito``: replace (substituir) ou rename (criar cópia com outro nome)."""
        alvo = f"/drives/{drive_id}/items/{pasta_id}:/{quote(nome)}:"
        if len(conteudo) <= LIMITE_UPLOAD_SIMPLES:
            r = self._req(
                "PUT", f"{alvo}/content?@microsoft.graph.conflictBehavior={conflito}", content=conteudo,
                headers={"Content-Type": "application/octet-stream"},
            )
            if r.status_code >= 400:
                raise ErroOneDrive(f"Não foi possível salvar “{nome}” no OneDrive (erro {r.status_code}).")
            return r.json()

        sessao = self._json(
            "POST", f"{alvo}/createUploadSession", json={"item": {"@microsoft.graph.conflictBehavior": conflito}}
        )
        url, total = sessao["uploadUrl"], len(conteudo)
        r = None
        for inicio in range(0, total, TAMANHO_BLOCO):
            bloco = conteudo[inicio : inicio + TAMANHO_BLOCO]
            fim = inicio + len(bloco) - 1
            r = self._req(
                "PUT", url, autenticar=False, content=bloco,
                headers={"Content-Length": str(len(bloco)), "Content-Range": f"bytes {inicio}-{fim}/{total}"},
            )
            if r.status_code >= 400:
                raise ErroOneDrive(f"Falha ao enviar “{nome}” para o OneDrive (erro {r.status_code}).")
        return r.json()

    def baixar_no_caminho(self, caminho: str, limite: int) -> bytes | None:
        """Conteúdo do arquivo, ou None se ele ainda não existe. Outros erros: exceção."""
        pasta, _, nome = caminho.rpartition("/")
        drive_id, pasta_id = self.resolver_pasta(pasta) if pasta else self.raiz()
        for filho in self._filhos(drive_id, pasta_id):
            if filho["name"].casefold() == nome.casefold() and "file" in filho:
                return self.baixar(drive_id, filho["id"], limite)
        return None

    def enviar_no_caminho(self, caminho: str, conteudo: bytes) -> dict:
        """Envia substituindo, ex.: 'Rede Lotus/Planilha de Notas.xlsx'."""
        pasta, _, nome = caminho.rpartition("/")
        drive_id, pasta_id = self.resolver_pasta(pasta) if pasta else self.raiz()
        return self.enviar(drive_id, pasta_id, nome, conteudo, conflito="replace")
