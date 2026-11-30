"""Leitura de DANFE em PDF (melhor esforço).

O PDF é apenas a *representação impressa* da nota, então a leitura é feita por
heurística: localizamos cada rótulo ("NATUREZA DA OPERAÇÃO", "VALOR TOTAL DA NOTA"...)
e pegamos o valor logo abaixo dele. A chave de acesso (44 dígitos) é validada
pelo dígito verificador e dela tiramos CNPJ do emitente, número, série e modelo
com 100% de certeza.

Um mesmo PDF pode conter várias DANFEs: as páginas são agrupadas pela chave.
PDFs digitalizados (imagem, sem texto) não são suportados — nesse caso o usuário
é orientado a enviar o XML.
"""
from __future__ import annotations

import io
import re
import unicodedata
from datetime import datetime

import pdfplumber

from .common import ErroLeitura, chave_valida, decompor_chave, numero_br, so_digitos

RE_CHAVE = re.compile(r"(?<!\d)((?:\d[\s.]?){43}\d)(?!\d)")
RE_DINHEIRO = re.compile(r"^-?\d{1,3}(?:\.\d{3})*,\d{2,4}$|^-?\d+,\d{2,4}$")
RE_DATA = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")
RE_CNPJ = re.compile(r"\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}|\d{3}\.?\d{3}\.?\d{3}-?\d{2}")
RE_PROTOCOLO = re.compile(r"\b(\d{15})\b")

PARADAS_TABELA = ("DADOS ADICIONAIS", "CALCULO DO ISSQN", "INFORMACOES COMPLEMENTARES", "RESERVADO AO FISCO")


def _norm(texto: str) -> str:
    """Maiúsculas e sem acentos, para comparar rótulos."""
    t = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in t if not unicodedata.combining(c)).upper()


# ----------------------------------------------------------------- linhas de palavras
class Linha:
    def __init__(self, palavras: list[dict]):
        self.palavras = sorted(palavras, key=lambda w: w["x0"])
        self.top = min(w["top"] for w in palavras)
        self.bottom = max(w["bottom"] for w in palavras)
        self.texto_norm = " ".join(_norm(w["text"]) for w in self.palavras)


def _agrupar_linhas(palavras: list[dict], tolerancia: float = 2.5) -> list[Linha]:
    palavras = sorted(palavras, key=lambda w: (round(w["top"]), w["x0"]))
    grupos: list[list[dict]] = []
    for w in palavras:
        if grupos and abs(grupos[-1][0]["top"] - w["top"]) <= tolerancia:
            grupos[-1].append(w)
        else:
            grupos.append([w])
    return [Linha(g) for g in grupos]


def _achar_rotulo(linhas: list[Linha], padrao: str):
    """Retorna (linha, x0, x1) do rótulo cujo texto normalizado casa com ``padrao``."""
    rx = re.compile(padrao)
    for ln in linhas:
        m = rx.search(ln.texto_norm)
        if not m:
            continue
        # mapeia posição do caractere -> palavra
        pos, inicio, fim = 0, None, None
        for w in ln.palavras:
            n = len(_norm(w["text"]))
            if inicio is None and pos + n > m.start():
                inicio = w
            if pos < m.end():
                fim = w
            pos += n + 1
        if inicio is not None and fim is not None:
            return ln, inicio["x0"], fim["x1"]
    return None


def _palavras_abaixo(linhas: list[Linha], ln: Linha, x0: float, janela: float = 20.0):
    """Palavras da primeira linha logo abaixo do rótulo, a partir de x0."""
    for outra in linhas:
        if outra.top <= ln.bottom - 1 or outra.top > ln.bottom + janela:
            continue
        cand = [w for w in outra.palavras if w["x0"] >= x0 - 3]
        if cand:
            return cand
    return []


def _texto_abaixo(linhas, padrao: str, max_gap: float = 12.0) -> str:
    achado = _achar_rotulo(linhas, padrao)
    if not achado:
        return ""
    ln, x0, _ = achado
    cand = _palavras_abaixo(linhas, ln, x0)
    if not cand:
        return ""
    sel = [cand[0]]
    for w in cand[1:]:
        if w["x0"] - sel[-1]["x1"] > max_gap:
            break
        sel.append(w)
    return " ".join(w["text"] for w in sel).strip()


def _valor_abaixo(linhas, padrao: str) -> float | None:
    achado = _achar_rotulo(linhas, padrao)
    if not achado:
        return None
    ln, x0, _ = achado
    for w in _palavras_abaixo(linhas, ln, x0):
        if RE_DINHEIRO.match(w["text"]):
            return numero_br(w["text"])
    return None


# ----------------------------------------------------------------- tabela de produtos
COLUNAS = [
    ("codigo", r"^COD|CODIGO"),
    ("descricao", r"DESCRI"),
    ("ncm", r"NCM"),
    ("cst", r"CST|CSOSN"),
    ("cfop", r"CFOP"),
    ("unidade", r"^UN(D|ID|IDADE|\.)?\b|^UNID"),
    ("quantidade", r"QUANT|QTD|QTDE"),
    ("valor_unitario", r"UNIT"),
    ("valor_desconto", r"DESC(\.|ONTO)"),
    ("valor_total", r"TOTAL|V\.? ?PROD"),
    ("icms_base", r"B\.? ?C|BASE"),
    ("icms_valor", r"(V\.?|VALOR) ?ICMS"),
    ("ipi_valor", r"(V\.?|VALOR) ?IPI"),
    ("icms_aliquota", r"ALIQ.*ICMS|ICMS.*ALIQ"),
    ("ipi_aliquota", r"ALIQ.*IPI|IPI.*ALIQ"),
]
NUMERICAS = {
    "quantidade", "valor_unitario", "valor_desconto", "valor_total", "icms_base",
    "icms_valor", "ipi_valor", "icms_aliquota", "ipi_aliquota",
}


def _clusters_cabecalho(palavras: list[dict]) -> list[dict]:
    """Agrupa palavras do cabeçalho em colunas (empilhadas ou muito próximas)."""
    clusters: list[dict] = []
    for w in sorted(palavras, key=lambda w: w["x0"]):
        alvo = None
        for c in clusters:
            sobrepoe = w["x0"] < c["x1"] - 1 and w["x1"] > c["x0"] + 1
            mesma_linha_colada = abs(w["top"] - c["top_ult"]) < 2.5 and 0 <= w["x0"] - c["x1"] < 2.6
            if sobrepoe or mesma_linha_colada:
                alvo = c
                break
        if alvo is None:
            clusters.append({"x0": w["x0"], "x1": w["x1"], "ws": [w], "top_ult": w["top"]})
        else:
            alvo["x0"] = min(alvo["x0"], w["x0"])
            alvo["x1"] = max(alvo["x1"], w["x1"])
            alvo["ws"].append(w)
            alvo["top_ult"] = w["top"]
    for c in clusters:
        ws = sorted(c["ws"], key=lambda w: (round(w["top"]), w["x0"]))
        c["texto"] = _norm(" ".join(w["text"] for w in ws))
    return sorted(clusters, key=lambda c: c["x0"])


def _ler_itens_pagina(page) -> list[dict]:
    palavras = page.extract_words(keep_blank_chars=False, use_text_flow=False, x_tolerance=1.5)
    if not palavras:
        return []
    linhas = _agrupar_linhas(palavras)
    idx_cab = next(
        (i for i, ln in enumerate(linhas) if "DESCRI" in ln.texto_norm and ("NCM" in ln.texto_norm or "CFOP" in ln.texto_norm)),
        None,
    )
    if idx_cab is None:
        return []
    cab = linhas[idx_cab]
    # Cabeçalhos podem ocupar 2 linhas ("VALOR / UNIT."); linhas logo abaixo só contam
    # se não tiverem números (senão já são o 1º produto).
    banda = [
        ln for ln in linhas
        if cab.top - 9 <= ln.top <= cab.top
        or (cab.top < ln.top <= cab.bottom + 6 and not re.search(r"\d", ln.texto_norm))
    ]
    fim_cab = max(ln.bottom for ln in banda)
    palavras_cab = [w for ln in banda for w in ln.palavras]
    clusters = _clusters_cabecalho(palavras_cab)

    colunas: list[dict] = []
    usados: set[str] = set()
    for c in clusters:
        nome = None
        for chave, rx in COLUNAS:
            if chave not in usados and re.search(rx, c["texto"]):
                nome = chave
                break
        colunas.append({"nome": nome, "x0": c["x0"], "x1": c["x1"]})
        if nome:
            usados.add(nome)
    if "descricao" not in usados:
        return []

    # Fronteiras entre colunas: preferir linhas verticais desenhadas no PDF
    verticais = sorted(
        {round(e["x0"], 1) for e in page.edges if e.get("orientation") == "v" and e["top"] <= fim_cab and e["bottom"] >= cab.top}
    )
    limites = []
    for a, b in zip(colunas, colunas[1:]):
        entre = [x for x in verticais if a["x1"] - 1 <= x <= b["x0"] + 1]
        limites.append(entre[0] if entre else (a["x1"] + b["x0"]) / 2)
    bordas = [float("-inf"), *limites, float("inf")]

    def coluna_de(w) -> str | None:
        cx = (w["x0"] + w["x1"]) / 2
        for i, col in enumerate(colunas):
            if bordas[i] <= cx < bordas[i + 1]:
                return col["nome"]
        return None

    itens: list[dict] = []
    for ln in linhas[idx_cab + 1 :]:
        if ln.top <= fim_cab:
            continue
        if any(p in ln.texto_norm for p in PARADAS_TABELA):
            break
        valores: dict[str, list[str]] = {}
        for w in ln.palavras:
            nome = coluna_de(w)
            if nome:
                valores.setdefault(nome, []).append(w["text"])
        if not valores:
            continue
        juntar = {k: " ".join(v) for k, v in valores.items()}
        tem_numeros = any(k in juntar and RE_DINHEIRO.match(juntar[k].replace(" ", "")) for k in ("valor_total", "quantidade"))
        ncm_ok = bool(re.fullmatch(r"\d{8}", juntar.get("ncm", "").replace(".", "")))
        if tem_numeros or ncm_ok:
            item = {"n_item": len(itens) + 1}
            for k, v in juntar.items():
                item[k] = numero_br(v.replace(" ", "")) if k in NUMERICAS else v
            itens.append(item)
        elif itens and set(juntar) <= {"descricao", "codigo"}:
            # continuação de descrição/código quebrados em várias linhas
            for k, v in juntar.items():
                itens[-1][k] = f"{itens[-1].get(k, '')} {v}".strip()
        elif itens and "descricao" in juntar and len(juntar) <= 2:
            itens[-1]["descricao"] = f"{itens[-1].get('descricao', '')} {juntar['descricao']}".strip()
    return itens


# ----------------------------------------------------------------- nota completa
def _brl(v: float) -> str:
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _data_iso(texto: str) -> str | None:
    m = RE_DATA.search(texto or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
    except ValueError:
        return None


def _chave_da_pagina(texto: str) -> str | None:
    for m in RE_CHAVE.finditer(texto):
        chave = so_digitos(m.group(1))
        if chave_valida(chave):
            return chave
    return None


def _ler_nota(paginas: list, textos: list[str], chave: str) -> dict:
    page = paginas[0]
    texto = textos[0]
    linhas = _agrupar_linhas(page.extract_words(x_tolerance=1.5))
    info = decompor_chave(chave)
    avisos = ["Dados lidos do PDF (DANFE). Confira os valores; se possível envie também o XML."]

    # Nome do emitente: canhoto "RECEBEMOS DE <EMITENTE> OS PRODUTOS..."
    emit_nome = ""
    m = re.search(r"RECEBEMOS DE\s+(.+?)\s+OS\s+PRODUTOS", " ".join(texto.split()), re.IGNORECASE)
    if m:
        emit_nome = m.group(1).strip()

    data_emissao = _data_iso(_texto_abaixo(linhas, r"DATA (DA|DE) EMISSAO"))
    if not data_emissao:
        data_emissao = _data_iso(texto)

    valor_total = _valor_abaixo(linhas, r"VALOR TOTAL DA NOTA|V\. ?TOTAL DA NOTA|VALOR TOTAL DA NF")
    valor_produtos = _valor_abaixo(linhas, r"VALOR TOTAL DOS PRODUTOS|V\. ?TOTAL (DOS )?PRODUTOS")

    protocolo = ""
    trecho_prot = _texto_abaixo(linhas, r"PROTOCOLO DE AUTORIZACAO", max_gap=40)
    mp = RE_PROTOCOLO.search(trecho_prot) if trecho_prot else None
    if mp:
        protocolo = mp.group(1)

    dest_nome = _texto_abaixo(linhas, r"NOME ?/ ?RAZAO SOCIAL")
    # o 2º "NOME/RAZÃO SOCIAL" costuma ser o do destinatário; o 1º pode ser do transportador
    dest_doc = ""
    achado = _achar_rotulo(linhas, r"DESTINATARIO ?/ ?REMETENTE")
    if achado:
        abaixo = [ln for ln in linhas if achado[0].bottom < ln.top < achado[0].bottom + 40]
        sub = _texto_abaixo(abaixo, r"NOME ?/ ?RAZAO SOCIAL")
        dest_nome = sub or dest_nome
        cnpj = _texto_abaixo(abaixo, r"CNPJ ?/ ?CPF")
        dest_doc = so_digitos(cnpj)

    itens: list[dict] = []
    for p in paginas:
        itens.extend(_ler_itens_pagina(p))
    for i, it in enumerate(itens, 1):
        it["n_item"] = i

    if not itens:
        avisos.append("Não foi possível ler a tabela de produtos deste PDF.")
    elif valor_produtos:
        soma = round(sum(it.get("valor_total") or 0 for it in itens), 2)
        if abs(soma - valor_produtos) > 0.05:
            avisos.append(
                f"Soma dos itens lidos ({_brl(soma)}) difere do total de produtos ({_brl(valor_produtos)}). Confira os itens."
            )

    return {
        "origem": "PDF",
        "chave": chave,
        "numero": info["numero"],
        "serie": info["serie"],
        "modelo": info["modelo"],
        "data_emissao": data_emissao,
        "data_saida_entrada": _data_iso(_texto_abaixo(linhas, r"DATA (DA|DE) SAIDA")),
        "natureza_operacao": _texto_abaixo(linhas, r"NATUREZA DA OPERACAO", max_gap=8),
        "tipo_operacao": "",
        "emitente": {"cnpj_cpf": info["emitente_cnpj"], "nome": emit_nome, "uf": info["uf"]},
        "destinatario": {"cnpj_cpf": dest_doc, "nome": dest_nome},
        "totais": {
            "base_icms": _valor_abaixo(linhas, r"BASE DE CALC(\.|ULO)? DO ICMS(?! S)"),
            "valor_icms": _valor_abaixo(linhas, r"VALOR DO ICMS(?! S)"),
            "valor_icms_st": _valor_abaixo(linhas, r"VALOR DO ICMS (ST|SUBST)"),
            "valor_produtos": valor_produtos,
            "valor_frete": _valor_abaixo(linhas, r"VALOR DO FRETE"),
            "valor_seguro": _valor_abaixo(linhas, r"VALOR DO SEGURO"),
            "valor_desconto": _valor_abaixo(linhas, r"\bDESCONTO"),
            "valor_ipi": _valor_abaixo(linhas, r"VALOR (TOTAL )?DO IPI"),
            "valor_outros": _valor_abaixo(linhas, r"OUTRAS DESP"),
            "valor_total": valor_total,
        },
        "transporte": {},
        "protocolo": protocolo,
        "situacao": "Autorizada (protocolo no DANFE)" if protocolo else "",
        "info_complementar": "",
        "itens": itens,
        "avisos": avisos,
    }


def ler_pdf(conteudo: bytes) -> list[dict]:
    try:
        pdf = pdfplumber.open(io.BytesIO(conteudo))
    except Exception as exc:  # noqa: BLE001 - pdfminer lança vários tipos
        raise ErroLeitura("O PDF está corrompido ou protegido por senha.") from exc

    with pdf:
        if len(pdf.pages) > 300:
            raise ErroLeitura("PDF com mais de 300 páginas. Divida o arquivo em partes menores.")
        textos = [(p.extract_text() or "") for p in pdf.pages]
        if not any(t.strip() for t in textos):
            raise ErroLeitura(
                "Este PDF é uma imagem digitalizada (sem texto). Não é possível ler os dados — envie o XML da nota."
            )

        grupos: list[tuple[str, list[int]]] = []
        for i, t in enumerate(textos):
            chave = _chave_da_pagina(t)
            if chave and (not grupos or grupos[-1][0] != chave):
                grupos.append((chave, [i]))
            elif grupos:
                grupos[-1][1].append(i)
        if not grupos:
            raise ErroLeitura(
                "Não encontramos a chave de acesso (44 dígitos) neste PDF. Ele é mesmo uma DANFE?"
            )

        return [_ler_nota([pdf.pages[i] for i in idx], [textos[i] for i in idx], chave) for chave, idx in grupos]
