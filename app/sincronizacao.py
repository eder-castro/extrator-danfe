"""Leitura da pasta de notas no OneDrive.

* Lê só o que é NOVO ou teve o CONTEÚDO alterado (comparando o "cTag" do OneDrive).
* Só uma leitura por vez (trava): se duas pessoas clicarem juntas, a segunda é
  avisada de que já há uma leitura em andamento.
* A listagem é rápida; o download e a leitura de cada arquivo acontecem nos
  workers (mesma fila justa dos arquivos arrastados na tela).
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import PurePosixPath

from sqlalchemy import select

from . import onedrive, processing
from .config import settings
from .db import Arquivo, ArquivoRemoto, Lote, SessionLocal, Usuario, agora, gravar_config

log = logging.getLogger("extrator.sincronizacao")

EXTENSOES = {".xml", ".pdf"}
_trava = threading.Lock()          # só uma leitura por vez
_guarda = threading.Lock()         # torna "pegar a trava + registrar quem pegou" atômico
_iniciada_por = ""


class LeituraEmAndamento(onedrive.ErroOneDrive):
    pass


def sincronizar(usuario_id: int) -> dict:
    global _iniciada_por
    with SessionLocal() as s:
        u = s.get(Usuario, usuario_id)
        nome = u.nome if u else "leitura automática"
    with _guarda:
        if not _trava.acquire(blocking=False):
            raise LeituraEmAndamento(
                f"Já existe uma leitura do OneDrive em andamento (iniciada por {_iniciada_por}). Aguarde."
            )
        _iniciada_por = nome
    try:
        return _sincronizar(usuario_id)
    finally:
        _trava.release()


def _sincronizar(usuario_id: int) -> dict:
    g = onedrive.Graph()
    drive_id, pasta_id = g.resolver_pasta(settings.onedrive_pasta_notas)
    encontrados = [
        f for f in g.listar_arquivos(drive_id, pasta_id) if PurePosixPath(f.nome).suffix.lower() in EXTENSOES
    ]
    ignorados = 0

    novos: list[tuple[ArquivoRemoto, onedrive.ItemRemoto]] = []
    with SessionLocal() as s:
        vistos = {(r.drive_id, r.item_id): r for r in s.scalars(select(ArquivoRemoto))}
        for f in encontrados:
            r = vistos.get((f.drive_id, f.item_id))
            if r is not None and r.ctag and r.ctag == f.ctag:
                continue  # já lido e não mudou
            if f.tamanho > settings.max_file_mb * 1024 * 1024:
                ignorados += 1
                continue
            if r is None:
                r = ArquivoRemoto(drive_id=f.drive_id, item_id=f.item_id)
                s.add(r)
            r.ctag, r.caminho, r.visto_em = f.ctag, f.caminho, agora()
            novos.append((r, f))

        lote_id = None
        ids: list[int] = []
        if novos:
            lote = Lote(usuario_id=usuario_id, nome=f"OneDrive – {datetime.now():%d/%m/%Y %H:%M}")
            s.add(lote)
            s.flush()
            arquivos = [
                Arquivo(
                    lote_id=lote.id,
                    usuario_id=usuario_id,
                    nome=f.caminho,
                    tipo=PurePosixPath(f.nome).suffix.lower()[1:],
                    origem="onedrive",
                    remoto_id=r.id,
                )
                for r, f in novos
            ]
            s.add_all(arquivos)
            s.commit()
            lote_id = lote.id
            ids = [a.id for a in arquivos]
        else:
            s.commit()

    if ids:
        processing.enfileirar(usuario_id, ids)
    resultado = {"lote_id": lote_id, "novos": len(ids), "total_na_pasta": len(encontrados), "grandes_demais": ignorados}
    gravar_config(sync_ultima=agora().isoformat(), sync_novos=str(len(ids)))
    log.info("Leitura do OneDrive: %s", resultado)
    return resultado
