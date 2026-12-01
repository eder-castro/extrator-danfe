"""Planilha única no OneDrive, sempre atualizada.

Uma thread em segundo plano verifica a cada poucos segundos:
  * se houve nota nova/alterada ("planilha suja") E a fila de processamento está
    vazia, gera a planilha com TODAS as notas e substitui o arquivo no OneDrive.
    Assim, 500 notas lidas de uma vez geram UMA atualização, não 500.
  * se a planilha estiver aberta/bloqueada (erro 423), tenta de novo depois.
  * se a leitura automática estiver ligada (SYNC_AUTO_MINUTOS), lê a pasta.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import func, select

from . import onedrive
from .config import settings
from .db import Arquivo, Nota, SessionLocal, Usuario, agora, gravar_config, ler_config
from .excel import gerar_planilha

log = logging.getLogger("extrator.planilha")

INTERVALO = int(os.getenv("PLANILHA_INTERVALO", "10"))  # segundos entre verificações
_suja = threading.Event()
_parar = threading.Event()
_thread: threading.Thread | None = None
_proxima_tentativa = 0.0


def marcar_suja() -> None:
    _suja.set()


def esta_suja() -> bool:
    return _suja.is_set()


def _fila_ociosa() -> bool:
    with SessionLocal() as s:
        n = s.scalar(
            select(func.count()).select_from(Arquivo).where(Arquivo.status.in_(["pendente", "processando"]))
        )
    return n == 0


def gerar_conteudo() -> tuple[bytes, int]:
    with SessionLocal() as s:
        nomes = {u.id: u.nome for u in s.scalars(select(Usuario)).all()}
        notas = s.scalars(select(Nota)).all()
        dados = [
            {
                "chave": n.chave,
                "origem": n.origem,
                "importado_por": nomes.get(n.importado_por_id, ""),
                "importado_em": n.importado_em,
                "dados": n.dados,
            }
            for n in notas
        ]
    leia_me = [
        "Planilha gerada automaticamente pelo Extrator de Notas Fiscais.",
        f"Última atualização: {datetime.now():%d/%m/%Y %H:%M}. Total de notas: {len(dados)}.",
        "",
        "ATENÇÃO: não edite esta planilha. Ela é substituída inteira a cada atualização",
        "e qualquer alteração feita aqui será perdida.",
        "Para análises, crie outra planilha e copie os dados ou use",
        "Dados > Obter Dados apontando para este arquivo.",
    ]
    return gerar_planilha(dados, leia_me=leia_me), len(dados)


def atualizar_agora() -> None:
    """Gera e envia a planilha (lança exceção em caso de erro)."""
    conteudo, total = gerar_conteudo()
    item = onedrive.Graph().enviar_no_caminho(settings.onedrive_planilha, conteudo)
    gravar_config(
        planilha_status="ok",
        planilha_msg="",
        planilha_url=item.get("webUrl", ""),
        planilha_atualizada_em=agora().isoformat(),
        planilha_notas=str(total),
    )
    log.info("Planilha atualizada no OneDrive (%d notas)", total)


def _ciclo() -> None:
    global _proxima_tentativa
    if not onedrive.conectado():
        return

    # leitura automática da pasta
    if settings.sync_auto_minutos > 0:
        ultima = ler_config("sync_ultima")
        vencida = not ultima or datetime.fromisoformat(ultima) < agora() - timedelta(minutes=settings.sync_auto_minutos)
        dono = ler_config("onedrive_conectado_por")
        if vencida and dono:
            from .sincronizacao import LeituraEmAndamento, sincronizar

            try:
                sincronizar(int(dono))
            except LeituraEmAndamento:
                pass
            except onedrive.ErroOneDrive as exc:
                gravar_config(sync_ultima=agora().isoformat(), sync_erro=str(exc))
                log.warning("Leitura automática falhou: %s", exc)

    if not _suja.is_set() or time.monotonic() < _proxima_tentativa or not _fila_ociosa():
        return
    _suja.clear()
    try:
        atualizar_agora()
    except onedrive.ArquivoEmUso:
        _suja.set()
        _proxima_tentativa = time.monotonic() + 60
        gravar_config(
            planilha_status="em_uso",
            planilha_msg="A planilha está aberta ou bloqueada no OneDrive. Tentaremos de novo em 1 minuto.",
        )
    except onedrive.NaoConectado as exc:
        gravar_config(planilha_status="erro", planilha_msg=str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("Falha ao atualizar a planilha")
        _suja.set()
        _proxima_tentativa = time.monotonic() + 120
        msg = str(exc) if isinstance(exc, onedrive.ErroOneDrive) else "Erro inesperado ao atualizar a planilha."
        gravar_config(planilha_status="erro", planilha_msg=msg + " Tentaremos de novo em 2 minutos.")


def _loop() -> None:
    while not _parar.wait(INTERVALO):
        try:
            _ciclo()
        except Exception:  # noqa: BLE001 - a thread nunca pode morrer
            log.exception("Erro no atualizador da planilha")


def iniciar() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _parar.clear()
    _suja.set()  # garante uma atualização após reiniciar
    _thread = threading.Thread(target=_loop, name="planilha", daemon=True)
    _thread.start()


def parar() -> None:
    _parar.set()
    if _thread:
        _thread.join(timeout=5)
