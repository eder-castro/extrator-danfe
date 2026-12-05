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
from .db import Arquivo, ArquivoNota, Nota, SessionLocal, Usuario, agora, gravar_config, ler_config
from .excel import gerar_planilha, ler_colunas_extras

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


def notas_para_planilha(s, notas: list[Nota]) -> list[dict]:
    """Notas no formato do gerador da planilha, com quem importou e de quais arquivos vieram."""
    nomes = {u.id: u.nome for u in s.scalars(select(Usuario)).all()}
    arquivos: dict[int, list[str]] = {}
    ids = [n.id for n in notas]
    for i in range(0, len(ids), 500):  # em blocos: o SQLite limita o tamanho do IN (...)
        consulta = (
            select(ArquivoNota.nota_id, Arquivo.nome)
            .join(Arquivo, Arquivo.id == ArquivoNota.arquivo_id)
            .where(ArquivoNota.nota_id.in_(ids[i : i + 500]))
            .order_by(Arquivo.id)
        )
        for nota_id, nome in s.execute(consulta):
            lista = arquivos.setdefault(nota_id, [])
            if nome not in lista:
                lista.append(nome)
    return [
        {
            "chave": n.chave,
            "origem": n.origem,
            "importado_por": nomes.get(n.importado_por_id, ""),
            "importado_em": n.importado_em,
            "arquivos": arquivos.get(n.id, []),
            "dados": n.dados,
        }
        for n in notas
    ]


def gerar_conteudo(atual: bytes | None = None) -> tuple[bytes, int]:
    with SessionLocal() as s:
        dados = notas_para_planilha(s, s.scalars(select(Nota)).all())
    leia_me = [
        "Planilha gerada automaticamente pelo Extrator de Notas Fiscais.",
        f"Última atualização: {datetime.now():%d/%m/%Y %H:%M}. Total de notas: {len(dados)}.",
        "",
        "ATENÇÃO: os dados das notas são regravados a cada atualização; alterações neles se perdem.",
        "",
        "Você PODE acrescentar colunas suas à direita na aba Notas (ex.: “Pago em”, “Centro de custo”,",
        "“Observação”). Elas são mantidas a cada atualização, ligadas à nota pela chave de acesso,",
        "e aparecem com o título em cor diferente. Fórmulas nessas colunas também são mantidas.",
        "Outras abas, gráficos e formatações que você criar aqui NÃO são mantidos:",
        "para isso, use outra planilha que busque os dados desta (Dados > Obter Dados).",
    ]
    return gerar_planilha(dados, leia_me=leia_me, extras=ler_colunas_extras(atual)), len(dados)


def atualizar_agora() -> None:
    """Gera e envia a planilha (lança exceção em caso de erro)."""
    g = onedrive.Graph()
    # baixa a versão atual para manter as colunas que os usuários acrescentaram;
    # se o download falhar (e não for "arquivo não existe"), não sobrescreve nada
    atual = g.baixar_no_caminho(settings.onedrive_planilha, limite=200 * 1024 * 1024)
    conteudo, total = gerar_conteudo(atual)
    item = g.enviar_no_caminho(settings.onedrive_planilha, conteudo)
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
