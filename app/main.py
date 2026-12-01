"""Aplicação web: Extrator de Notas Fiscais."""
from __future__ import annotations

import logging
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func, select
from starlette.middleware.sessions import SessionMiddleware

from . import onedrive, planilha, processing, sincronizacao
from .auth import admin_atual, admin_csrf, usuario_atual, usuario_atual_opcional, verificar_csrf
from .auth import router as auth_router
from .config import settings
from .db import Arquivo, ArquivoNota, Lote, Nota, SessionLocal, Usuario, agora, init_db, ler_config
from .excel import gerar_planilha

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("extrator")

BASE = Path(__file__).parent
EXTENSOES = {".xml", ".pdf"}
MAX_BYTES = settings.max_file_mb * 1024 * 1024
MAX_ZIP_ARQUIVOS = 5000
MAX_ZIP_TOTAL = 2 * 1024 * 1024 * 1024  # 2 GB descompactados


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    processing.iniciar_workers()
    planilha.iniciar()
    if not (settings.allowed_emails or settings.admin_emails or settings.allowed_email_domains):
        log.warning("Nenhum e-mail liberado (ALLOWED_EMAILS / ADMIN_EMAILS): ninguém conseguirá entrar.")
    log.info("Servidor pronto (%d workers)", settings.max_workers)
    yield
    planilha.parar()
    processing.parar_workers()


app = FastAPI(title="Extrator de Notas Fiscais", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie="extrator_sessao",
    max_age=12 * 3600,
    same_site="lax",
    https_only=settings.azure_redirect_uri.startswith("https://"),
)
app.include_router(auth_router)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@app.middleware("http")
async def cabecalhos_seguranca(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


# ------------------------------------------------------------------ páginas
@app.get("/")
def inicio(request: Request):
    if usuario_atual_opcional(request) is None:
        return RedirectResponse("/login", 303)
    return FileResponse(BASE / "static" / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/saude")
def saude():
    return {"ok": True}


# ------------------------------------------------------------------ API
@app.get("/api/me")
def me(request: Request, u: Usuario = Depends(usuario_atual)):
    return {
        "nome": u.nome,
        "email": u.email,
        "csrf": request.session.get("csrf"),
        "admin": settings.eh_admin(u.email),
    }


# ------------------------------------------------------------------ OneDrive
@app.get("/api/onedrive/status")
def onedrive_status(u: Usuario = Depends(usuario_atual)):
    return {
        "configurado": settings.microsoft_configured,
        "conectado": onedrive.conectado(),
        "conta": ler_config("onedrive_conta"),
        "pasta": settings.onedrive_pasta_notas,
        "planilha_caminho": settings.onedrive_planilha,
        "planilha_url": ler_config("planilha_url"),
        "planilha_atualizada_em": ler_config("planilha_atualizada_em"),
        "planilha_notas": ler_config("planilha_notas"),
        "planilha_status": "pendente" if planilha.esta_suja() and onedrive.conectado() else ler_config("planilha_status"),
        "planilha_msg": ler_config("planilha_msg"),
        "sync_ultima": ler_config("sync_ultima"),
        "sync_auto_minutos": settings.sync_auto_minutos,
        "admin": settings.eh_admin(u.email),
    }


@app.post("/api/onedrive/sincronizar")
def onedrive_sincronizar(u: Usuario = Depends(verificar_csrf)):
    try:
        return sincronizacao.sincronizar(u.id)
    except sincronizacao.LeituraEmAndamento as exc:
        raise HTTPException(409, str(exc)) from None
    except onedrive.NaoConectado as exc:
        raise HTTPException(409, str(exc)) from None
    except onedrive.ErroOneDrive as exc:
        raise HTTPException(502, str(exc)) from None


@app.post("/api/onedrive/planilha")
def onedrive_atualizar_planilha(_: Usuario = Depends(verificar_csrf)):
    planilha.marcar_suja()
    return {"ok": True}


@app.get("/onedrive/conectar")
def onedrive_conectar(request: Request, _: Usuario = Depends(admin_atual)):
    if not settings.microsoft_configured:
        raise HTTPException(400, "Configure AZURE_CLIENT_ID e AZURE_CLIENT_SECRET primeiro.")
    return onedrive.iniciar_conexao(request)


@app.post("/api/onedrive/desconectar")
def onedrive_desconectar(_: Usuario = Depends(admin_csrf)):
    onedrive.desconectar()
    return {"ok": True}


@app.get("/api/status")
def status_servidor(_: Usuario = Depends(usuario_atual)):
    return {"fila": processing.tamanho_fila(), "workers": settings.max_workers}


class NovoLote(BaseModel):
    nome: str = ""


@app.post("/api/lotes")
def criar_lote(dados: NovoLote, u: Usuario = Depends(verificar_csrf)):
    with SessionLocal() as s:
        nome = dados.nome.strip()[:200] or datetime.now().strftime("Envio de %d/%m/%Y %H:%M")
        lote = Lote(usuario_id=u.id, nome=nome)
        s.add(lote)
        s.commit()
        return {"id": lote.id, "nome": lote.nome}


def _lote_do_usuario(s, lote_id: int, u: Usuario) -> Lote:
    lote = s.get(Lote, lote_id)
    if lote is None or lote.usuario_id != u.id:
        raise HTTPException(404, "Envio não encontrado.")
    return lote


def _salvar_stream(origem, destino: Path, limite: int) -> int:
    total = 0
    with destino.open("wb") as out:
        while True:
            bloco = origem.read(1024 * 1024)
            if not bloco:
                break
            total += len(bloco)
            if total > limite:
                out.close()
                destino.unlink(missing_ok=True)
                raise ValueError("grande demais")
            out.write(bloco)
    return total


@app.post("/api/lotes/{lote_id}/arquivos")
def enviar_arquivos(lote_id: int, arquivos: list[UploadFile] = File(...), u: Usuario = Depends(verificar_csrf)):
    with SessionLocal() as s:
        _lote_do_usuario(s, lote_id, u)
        pendentes = s.scalar(
            select(func.count()).select_from(Arquivo).where(
                Arquivo.usuario_id == u.id, Arquivo.status.in_(["pendente", "processando"])
            )
        )
    if pendentes + len(arquivos) > settings.max_pendentes_por_usuario:
        raise HTTPException(
            429,
            f"Você já tem {pendentes} arquivos aguardando processamento. "
            "Espere alguns terminarem e envie o restante em seguida.",
        )

    pasta = settings.upload_dir / str(lote_id)
    pasta.mkdir(parents=True, exist_ok=True)
    aceitos: list[tuple[str, str, Path]] = []  # (nome original, tipo, caminho)
    recusados: list[dict] = []

    for up in arquivos:
        nome = (up.filename or "arquivo").replace("\\", "/")[-500:]
        ext = Path(nome).suffix.lower()
        if ext == ".zip":
            tmp = pasta / f"{uuid.uuid4().hex}.zip"
            try:
                _salvar_stream(up.file, tmp, MAX_ZIP_TOTAL)
                aceitos.extend(_expandir_zip(tmp, nome, pasta, recusados))
            except (ValueError, zipfile.BadZipFile):
                recusados.append({"nome": nome, "motivo": "Arquivo ZIP inválido ou grande demais."})
            finally:
                tmp.unlink(missing_ok=True)
            continue
        if ext not in EXTENSOES:
            recusados.append({"nome": nome, "motivo": "Tipo de arquivo não suportado (use XML ou PDF)."})
            continue
        destino = pasta / f"{uuid.uuid4().hex}{ext}"
        try:
            _salvar_stream(up.file, destino, MAX_BYTES)
        except ValueError:
            recusados.append({"nome": nome, "motivo": f"Arquivo maior que {settings.max_file_mb} MB."})
            continue
        aceitos.append((nome, ext[1:], destino))

    ids: list[dict] = []
    if aceitos:
        with SessionLocal() as s:
            objs = [
                Arquivo(lote_id=lote_id, usuario_id=u.id, nome=n, tipo=t, caminho=str(c)) for n, t, c in aceitos
            ]
            s.add_all(objs)
            s.commit()
            ids = [{"id": a.id, "nome": a.nome, "status": a.status, "mensagem": ""} for a in objs]
        processing.enfileirar(u.id, [a["id"] for a in ids])

    return {"aceitos": ids, "recusados": recusados}


def _expandir_zip(zip_path: Path, nome_zip: str, pasta: Path, recusados: list) -> list[tuple[str, str, Path]]:
    saida = []
    total = 0
    with zipfile.ZipFile(zip_path) as zf:
        membros = [m for m in zf.infolist() if not m.is_dir()]
        if len(membros) > MAX_ZIP_ARQUIVOS:
            raise ValueError("muitos arquivos")
        for m in membros:
            ext = Path(m.filename).suffix.lower()
            nome = f"{nome_zip}/{m.filename}"[-500:]
            if ext not in EXTENSOES:
                if not Path(m.filename).name.startswith("."):
                    recusados.append({"nome": nome, "motivo": "Tipo de arquivo não suportado (use XML ou PDF)."})
                continue
            destino = pasta / f"{uuid.uuid4().hex}{ext}"
            try:
                with zf.open(m) as src:
                    total += _salvar_stream(src, destino, MAX_BYTES)
            except ValueError:
                recusados.append({"nome": nome, "motivo": f"Arquivo maior que {settings.max_file_mb} MB."})
                continue
            if total > MAX_ZIP_TOTAL:
                destino.unlink(missing_ok=True)
                raise ValueError("zip grande demais")
            saida.append((nome, ext[1:], destino))
    return saida


def _resumo(s, lote_ids: list[int]) -> dict[int, dict]:
    linhas = s.execute(
        select(Arquivo.lote_id, Arquivo.status, func.count())
        .where(Arquivo.lote_id.in_(lote_ids))
        .group_by(Arquivo.lote_id, Arquivo.status)
    ).all()
    res: dict[int, dict] = {lid: {} for lid in lote_ids}
    for lid, st, n in linhas:
        res[lid][st] = n
    return res


@app.get("/api/lotes")
def listar_lotes(u: Usuario = Depends(usuario_atual)):
    with SessionLocal() as s:
        lotes = s.scalars(
            select(Lote).where(Lote.usuario_id == u.id).order_by(Lote.id.desc()).limit(50)
        ).all()
        resumo = _resumo(s, [l.id for l in lotes])
        return [
            {"id": l.id, "nome": l.nome, "criado_em": l.criado_em.isoformat() + "Z", "contagem": resumo[l.id]}
            for l in lotes
            if resumo[l.id]
        ]


@app.get("/api/lotes/{lote_id}")
def ver_lote(lote_id: int, apos_id: int = 0, alterados_desde: str = "", u: Usuario = Depends(usuario_atual)):
    """Situação do envio. Para não pesar com milhares de arquivos, devolve só o que mudou."""
    agora_srv = agora()  # capturado ANTES da consulta: nada escapa entre uma consulta e outra
    with SessionLocal() as s:
        lote = _lote_do_usuario(s, lote_id, u)
        q = select(Arquivo).where(Arquivo.lote_id == lote_id)
        if alterados_desde:
            try:
                desde = datetime.fromisoformat(alterados_desde.rstrip("Z"))
            except ValueError:
                raise HTTPException(400, "Data inválida") from None
            q = q.where((Arquivo.processado_em >= desde) | (Arquivo.id > apos_id))
        arquivos = s.scalars(q.order_by(Arquivo.id)).all()
        return {
            "id": lote.id,
            "nome": lote.nome,
            "contagem": _resumo(s, [lote_id])[lote_id],
            "servidor_agora": agora_srv.isoformat(),
            "arquivos": [{"id": a.id, "nome": a.nome, "status": a.status, "mensagem": a.mensagem} for a in arquivos],
        }


def _notas_para_planilha(s, notas: list[Nota]) -> list[dict]:
    nomes = {u.id: u.nome for u in s.scalars(select(Usuario)).all()}
    return [
        {
            "chave": n.chave,
            "origem": n.origem,
            "importado_por": nomes.get(n.importado_por_id, ""),
            "importado_em": n.importado_em,
            "dados": n.dados,
        }
        for n in notas
    ]


def _resposta_excel(conteudo: bytes, nome: str) -> Response:
    return Response(
        conteudo,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{nome}"', "Cache-Control": "no-store"},
    )


@app.get("/api/lotes/{lote_id}/excel")
def excel_lote(lote_id: int, u: Usuario = Depends(usuario_atual)):
    with SessionLocal() as s:
        _lote_do_usuario(s, lote_id, u)
        notas = s.scalars(
            select(Nota)
            .join(ArquivoNota, ArquivoNota.nota_id == Nota.id)
            .join(Arquivo, Arquivo.id == ArquivoNota.arquivo_id)
            .where(Arquivo.lote_id == lote_id)
            .distinct()
        ).all()
        arquivos = s.scalars(select(Arquivo).where(Arquivo.lote_id == lote_id).order_by(Arquivo.id)).all()
        rotulos = {
            "ok": "Lida", "atualizada": "Atualizada", "duplicada": "Já existia", "erro": "Erro",
            "ignorado": "Ignorado", "pendente": "Aguardando", "processando": "Processando",
        }
        ocorr = [{"arquivo": a.nome, "status": rotulos.get(a.status, a.status), "mensagem": a.mensagem} for a in arquivos]
        dados = _notas_para_planilha(s, notas)
    return _resposta_excel(gerar_planilha(dados, ocorr), f"notas_envio_{lote_id}.xlsx")


@app.get("/api/exportar")
def exportar_periodo(inicio: date, fim: date, u: Usuario = Depends(usuario_atual)):
    if fim < inicio:
        raise HTTPException(400, "A data final deve ser depois da inicial.")
    with SessionLocal() as s:
        notas = s.scalars(
            select(Nota).where(
                Nota.data_emissao >= datetime.combine(inicio, datetime.min.time()),
                Nota.data_emissao < datetime.combine(fim + timedelta(days=1), datetime.min.time()),
            )
        ).all()
        if not notas:
            raise HTTPException(404, "Nenhuma nota encontrada nesse período.")
        dados = _notas_para_planilha(s, notas)
    return _resposta_excel(gerar_planilha(dados), f"notas_{inicio:%Y%m%d}_a_{fim:%Y%m%d}.xlsx")


@app.get("/api/estatisticas")
def estatisticas(_: Usuario = Depends(usuario_atual)):
    with SessionLocal() as s:
        total, soma = s.execute(select(func.count(Nota.id), func.coalesce(func.sum(Nota.valor_total), 0))).one()
        return {"total_notas": total, "valor_total": float(soma)}

