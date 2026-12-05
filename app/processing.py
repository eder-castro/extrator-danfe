"""Processamento dos arquivos em segundo plano, com controle de concorrência.

Camadas de proteção:

1. **Pool limitado de workers** (``MAX_WORKERS``): no máximo N arquivos são lidos ao
   mesmo tempo, não importa quantos usuários estejam enviando.
2. **Fila justa por usuário** (round-robin): se a Ana enviar 3.000 arquivos e o Bruno
   enviar 5, os do Bruno não ficam esperando os da Ana terminarem — os workers
   alternam entre as filas de cada usuário.
3. **Reserva atômica do arquivo** (``UPDATE ... WHERE status='pendente'``): um arquivo
   nunca é processado duas vezes, mesmo que seja reenfileirado após uma queda.
4. **Chave de acesso UNIQUE no banco**: duas pessoas enviando a mesma nota ao mesmo
   tempo -> só uma é gravada; a outra vira "duplicada" (sem erro para o usuário).
5. **Optimistic lock** (``Nota.versao``): quando o XML chega e substitui dados que
   vieram de um PDF, a gravação só acontece se a nota não mudou no meio do caminho;
   senão, tenta de novo com os dados atualizados.
6. **Limite de pendências por usuário** (verificado no upload, em ``main.py``).
"""
from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm.exc import StaleDataError

from .config import settings
from . import onedrive, planilha
from .db import Arquivo, ArquivoNota, ArquivoRemoto, Nota, SessionLocal, Usuario, agora
from .parsers.common import ErroLeitura, NaoEhNota, chave_provisoria_de, eh_provisoria
from .parsers.danfe_pdf import ler_pdf
from .parsers.nfe_xml import ler_xml
from .parsers.referencias import completar_pedido_e_contrato

log = logging.getLogger("extrator.processamento")

_SQLITE = settings.database_url.startswith("sqlite")
# SQLite aceita um escritor por vez; serializamos as gravações dentro do processo
# para evitar "database is locked". (A leitura dos arquivos continua em paralelo.)
_lock_escrita = threading.Lock() if _SQLITE else None


class _FilaJusta:
    """Fila round-robin: uma sub-fila por usuário."""

    def __init__(self) -> None:
        self._filas: OrderedDict[int, deque[int]] = OrderedDict()
        self._cond = threading.Condition()
        self._parar = False

    def colocar(self, usuario_id: int, arquivo_id: int) -> None:
        with self._cond:
            self._filas.setdefault(usuario_id, deque()).append(arquivo_id)
            self._cond.notify()

    def pegar(self) -> int | None:
        with self._cond:
            while not self._filas and not self._parar:
                self._cond.wait()
            if self._parar:
                return None
            usuario_id, fila = next(iter(self._filas.items()))
            arquivo_id = fila.popleft()
            # move o usuário para o fim da fila (vez do próximo)
            del self._filas[usuario_id]
            if fila:
                self._filas[usuario_id] = fila
            return arquivo_id

    def parar(self) -> None:
        with self._cond:
            self._parar = True
            self._cond.notify_all()

    def tamanho(self) -> int:
        with self._cond:
            return sum(len(f) for f in self._filas.values())


_fila = _FilaJusta()
_threads: list[threading.Thread] = []


def iniciar_workers() -> None:
    if _threads:
        return
    _fila._parar = False
    for i in range(settings.max_workers):
        t = threading.Thread(target=_loop_worker, name=f"worker-{i + 1}", daemon=True)
        t.start()
        _threads.append(t)
    _recuperar_pendentes()


def parar_workers() -> None:
    _fila.parar()
    for t in _threads:
        t.join(timeout=5)
    _threads.clear()


def enfileirar(usuario_id: int, arquivo_ids: list[int]) -> None:
    for aid in arquivo_ids:
        _fila.colocar(usuario_id, aid)


def tamanho_fila() -> int:
    return _fila.tamanho()


def _recuperar_pendentes() -> None:
    """Após reinício do servidor, retoma arquivos que ficaram no meio do caminho."""
    with SessionLocal() as s:
        s.execute(update(Arquivo).where(Arquivo.status == "processando").values(status="pendente"))
        s.commit()
        pendentes = s.execute(
            select(Arquivo.id, Arquivo.usuario_id).where(Arquivo.status == "pendente").order_by(Arquivo.id)
        ).all()
    for aid, uid in pendentes:
        _fila.colocar(uid, aid)
    if pendentes:
        log.info("Retomando %d arquivo(s) pendente(s)", len(pendentes))


def _loop_worker() -> None:
    while True:
        aid = _fila.pegar()
        if aid is None:
            return
        try:
            processar_arquivo(aid)
        except Exception:  # noqa: BLE001 - worker nunca pode morrer
            log.exception("Falha inesperada processando arquivo %s", aid)


# ------------------------------------------------------------------ processamento
def _reservar(aid: int) -> Arquivo | None:
    with SessionLocal() as s:
        res = s.execute(
            update(Arquivo)
            .where(Arquivo.id == aid, Arquivo.status == "pendente")
            .values(status="processando")
        )
        s.commit()
        if res.rowcount != 1:
            return None  # já foi pego por outro worker ou não existe
        return s.get(Arquivo, aid)


def _finalizar(aid: int, status: str, mensagem: str, vinculos: list[tuple[int, str]] | None = None) -> None:
    for tentativa in range(5):
        try:
            with SessionLocal() as s:
                arq = s.get(Arquivo, aid)
                arq.status = status
                arq.mensagem = mensagem[:4000]
                arq.processado_em = agora()
                for nota_id, resultado in vinculos or []:
                    s.merge(ArquivoNota(arquivo_id=aid, nota_id=nota_id, resultado=resultado))
                s.commit()
                return
        except OperationalError:
            if tentativa == 4:
                raise


def _esquecer_remoto(remoto_id: int | None) -> None:
    """Falha ao baixar do OneDrive: limpa o cTag para a próxima leitura tentar de novo."""
    if remoto_id:
        with SessionLocal() as s:
            r = s.get(ArquivoRemoto, remoto_id)
            if r:
                r.ctag = ""
                s.commit()


def _obter_conteudo(arq: Arquivo) -> bytes:
    if arq.origem == "onedrive":
        with SessionLocal() as s:
            r = s.get(ArquivoRemoto, arq.remoto_id)
        return onedrive.Graph().baixar(r.drive_id, r.item_id, settings.max_file_mb * 1024 * 1024)
    return Path(arq.caminho).read_bytes()


def _tipo_real(conteudo: bytes, tipo_pela_extensao: str) -> str:
    """Decide pelo conteúdo (um XML salvo com nome .pdf, ou vice-versa, ainda funciona)."""
    inicio = conteudo[:1024].lstrip(b"\xef\xbb\xbf \t\r\n")
    if inicio.startswith(b"%PDF"):
        return "pdf"
    if inicio.startswith(b"<"):
        return "xml"
    return tipo_pela_extensao


def processar_arquivo(aid: int) -> None:
    arq = _reservar(aid)
    if arq is None:
        return
    try:
        conteudo = _obter_conteudo(arq)
        notas = [ler_xml(conteudo)] if _tipo_real(conteudo, arq.tipo) == "xml" else ler_pdf(conteudo)
    except NaoEhNota as exc:
        _finalizar(aid, "ignorado", str(exc))
        return
    except ErroLeitura as exc:
        _finalizar(aid, "erro", str(exc))
        return
    except onedrive.ErroOneDrive as exc:
        _esquecer_remoto(arq.remoto_id)
        _finalizar(aid, "erro", f"{exc} O arquivo será lido de novo na próxima leitura do OneDrive.")
        return
    except FileNotFoundError:
        _finalizar(aid, "erro", "O arquivo enviado não foi encontrado no servidor. Envie novamente.")
        return
    except Exception:  # noqa: BLE001
        log.exception("Erro lendo %s", arq.nome)
        _finalizar(aid, "erro", "Não foi possível ler este arquivo (formato inesperado).")
        return
    finally:
        if arq.origem == "upload" and arq.caminho:
            Path(arq.caminho).unlink(missing_ok=True)

    resultados: list[tuple[Nota, str]] = []
    try:
        for dados in notas:
            resultados.append(_gravar_nota(dados, arq.usuario_id))
    except Exception:  # noqa: BLE001
        log.exception("Erro gravando nota de %s", arq.nome)
        _finalizar(aid, "erro", "Erro ao salvar os dados no banco. Tente enviar novamente.")
        return

    tipos = {r for _, r in resultados}
    if tipos == {"duplicada"}:
        status = "duplicada"
    elif "atualizada" in tipos:
        status = "atualizada"
    else:
        status = "ok"

    mensagem = _mensagem(resultados, notas)
    if tipos & {"nova", "atualizada"}:
        planilha.marcar_suja()
        if arq.origem == "upload" and settings.onedrive_copiar_envios and onedrive.conectado():
            aviso = _copiar_para_onedrive(arq, conteudo, notas[0])
            if aviso:
                mensagem += "\n" + aviso
    _finalizar(aid, status, mensagem, [(n.id, r) for n, r in resultados])


def _copiar_para_onedrive(arq: Arquivo, conteudo: bytes, dados: dict) -> str:
    """Guarda a nota arrastada na tela em Notas/Enviadas pelo app/AAAA-MM/, e marca
    como já lida para a leitura da pasta não processá-la de novo."""
    try:
        g = onedrive.Graph()
        drive_id, pasta_id = g.resolver_pasta(settings.onedrive_pasta_notas)
        for parte in [settings.onedrive_pasta_envios, (dados.get("data_emissao") or "")[:7] or "sem-data"]:
            pasta_id = g.garantir_subpasta(drive_id, pasta_id, parte)
        nome = Path(arq.nome).name
        item = g.enviar(drive_id, pasta_id, nome, conteudo, conflito="rename")
        with SessionLocal() as s:
            d = (item.get("parentReference") or {}).get("driveId", drive_id)
            if s.scalar(select(ArquivoRemoto).where(ArquivoRemoto.drive_id == d, ArquivoRemoto.item_id == item["id"])) is None:
                s.add(ArquivoRemoto(drive_id=d, item_id=item["id"], caminho=f"{settings.onedrive_pasta_envios}/{nome}",
                                    ctag=item.get("cTag", "")))
                s.commit()
        return ""
    except Exception as exc:  # noqa: BLE001 - copiar é um extra; a nota já foi lida
        log.warning("Não foi possível copiar %s para o OneDrive: %s", arq.nome, exc)
        return "Atenção: a nota foi lida, mas não foi possível guardar uma cópia no OneDrive."


def _brl(v: float | None) -> str:
    if v is None:
        return "-"
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _mensagem(resultados: list[tuple[Nota, str]], notas: list[dict]) -> str:
    partes = []
    for (nota, resultado), dados in zip(resultados, notas):
        desc = f"NF {nota.numero} · {nota.emitente_nome or nota.emitente_cnpj} · {_brl(nota.valor_total)}"
        if resultado == "duplicada":
            quem = nota.importado_por.nome if nota.importado_por else "outro usuário"
            quando = nota.importado_em.strftime("%d/%m/%Y")
            partes.append(f"{desc} — já havia sido importada por {quem} em {quando}.")
        elif resultado == "atualizada":
            partes.append(f"{desc} — dados anteriores substituídos pelos deste arquivo (mais completos).")
        else:
            avisos = dados.get("avisos") or []
            partes.append(desc + (" — Atenção: " + " ".join(avisos) if avisos else ""))
    return "\n".join(partes)


def _campos_nota(dados: dict) -> dict:
    data = dados.get("data_emissao")
    return {
        "numero": dados.get("numero") or "",
        "serie": dados.get("serie") or "",
        "data_emissao": datetime.fromisoformat(data) if data else None,
        "emitente_cnpj": (dados.get("emitente") or {}).get("cnpj_cpf", ""),
        "emitente_nome": ((dados.get("emitente") or {}).get("nome") or "")[:255],
        "valor_total": (dados.get("totais") or {}).get("valor_total") or 0.0,
        "origem": dados["origem"],
        "dados_json": json.dumps(dados, ensure_ascii=False),
    }


def _gravar_nota(dados: dict, usuario_id: int) -> tuple[Nota, str]:
    """Insere a nota ou trata duplicidade, com novas tentativas em caso de corrida."""
    completar_pedido_e_contrato(dados)
    ultimo_erro: Exception | None = None
    for _ in range(8):
        try:
            if _lock_escrita:
                with _lock_escrita:
                    return _tentar_gravar(dados, usuario_id)
            return _tentar_gravar(dados, usuario_id)
        except (IntegrityError, StaleDataError, OperationalError) as exc:
            # IntegrityError: outro worker/servidor inseriu a mesma chave agora
            # StaleDataError: a nota foi alterada entre a leitura e a gravação
            # OperationalError: banco ocupado
            ultimo_erro = exc
            continue
    raise RuntimeError("Não foi possível gravar a nota após várias tentativas") from ultimo_erro


# Quanto maior, mais confiável. Uma nota só é sobrescrita por uma leitura melhor.
CONFIANCA = {"OCR": 1, "PDF": 2, "XML": 3}


def _completar_pelo_cadastro(s, dados: dict) -> None:
    """Nome do fornecedor ilegível (scan)? Usa o nome de outra nota do mesmo CNPJ."""
    emit = dados.get("emitente") or {}
    if emit.get("nome") or not emit.get("cnpj_cpf"):
        return
    nome = s.scalar(
        select(Nota.emitente_nome)
        .where(Nota.emitente_cnpj == emit["cnpj_cpf"], Nota.emitente_nome != "")
        .order_by(Nota.origem.desc(), Nota.id.desc())
        .limit(1)
    )
    if nome:
        emit["nome"] = nome
        dados.setdefault("avisos", []).append("Nome do fornecedor completado a partir de outra nota do mesmo CNPJ.")


def _tentar_gravar(dados: dict, usuario_id: int) -> tuple[Nota, str]:
    with SessionLocal() as s:
        _completar_pelo_cadastro(s, dados)
        chave = dados["chave"]
        existente = s.scalar(select(Nota).where(Nota.chave == chave))
        if existente is None and not eh_provisoria(chave):
            # a mesma nota pode ter entrado antes por um scan sem chave legível
            existente = s.scalar(select(Nota).where(Nota.chave == chave_provisoria_de(chave)))
        if existente is None and eh_provisoria(chave):
            # ...ou já existir com a chave real (XML/PDF) e agora chegou o scan
            existente = s.scalar(
                select(Nota).where(
                    Nota.emitente_cnpj == dados["emitente"]["cnpj_cpf"],
                    Nota.numero == dados["numero"],
                    Nota.serie == dados["serie"],
                )
            )
        if existente is not None:
            melhora = CONFIANCA.get(dados["origem"], 0) > CONFIANCA.get(existente.origem, 0)
            ganha_chave = eh_provisoria(existente.chave) and not eh_provisoria(chave)
            if melhora or ganha_chave:
                if ganha_chave:
                    existente.chave = chave
                if melhora or not existente.dados.get("itens"):
                    for k, v in _campos_nota(dados).items():
                        setattr(existente, k, v)
                s.commit()  # UPDATE ... WHERE versao = <lida>  (optimistic lock)
                s.refresh(existente, ["importado_por"])
                return existente, "atualizada"
            s.refresh(existente, ["importado_por"])
            return existente, "duplicada"

        nota = Nota(chave=chave, importado_por_id=usuario_id, **_campos_nota(dados))
        s.add(nota)
        s.commit()  # UNIQUE(chave) garante que só um insere
        nota.importado_por = s.get(Usuario, usuario_id)
        return nota, "nova"
