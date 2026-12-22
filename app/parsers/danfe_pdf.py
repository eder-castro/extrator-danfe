"""Leitura de DANFE em PDF (melhor esforço), digital ou escaneado.

O PDF é apenas a *representação impressa* da nota, então a leitura é feita por
heurística: localizamos cada rótulo ("NATUREZA DA OPERAÇÃO", "VALOR TOTAL DA NOTA"...)
e pegamos o valor logo abaixo dele. A chave de acesso (44 dígitos) é validada
pelo dígito verificador e dela tiramos CNPJ do emitente, número, série e modelo
com 100% de certeza.

* Um mesmo PDF pode conter várias DANFEs: as páginas são agrupadas pela chave.
* Páginas de **boleto / comprovante de pagamento** anexadas são descartadas.
* Páginas sem texto (escaneadas) passam por **OCR** (ver ``ocr.py``), que entrega
  palavras com coordenadas no mesmo formato do pdfplumber; o resto do leitor é o
  mesmo. No OCR a chave vem preferencialmente do **código de barras**.
* Os números lidos são conferidos entre si (itens × total de produtos, total da
  nota × soma dos impostos/frete, total × duplicatas) e cada divergência vira aviso.
"""
from __future__ import annotations

import io
import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

import pdfplumber

from . import ocr
from .common import (
    ErroLeitura,
    NaoEhNota,
    chave_provisoria,
    chave_valida,
    cnpj_valido,
    decompor_chave,
    numero_br,
    so_digitos,
    UF_POR_CODIGO,
)

RE_CHAVE = re.compile(r"(?<!\d)((?:\d[\s.]?){43}\d)(?!\d)")
RE_DINHEIRO = re.compile(r"^-?\d{1,3}(?:\.\d{3})*,\d{2,4}$|^-?\d+,\d{2,4}$")
RE_VALOR_TXT = re.compile(r"(?<![\d,.])(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})(?![\d,])")
RE_DATA = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")
RE_CNPJ_TXT = re.compile(r"(?<!\d)(\d{2}[.,]?\d{3}[.,]?\d{3}\s?/?\s?\d{4}\s?-?\s?\d{2})(?!\d)")
RE_PROTOCOLO = re.compile(r"\b(\d{15})\b")
RE_NUMERO_NF = re.compile(r"N[º°O0o]\s*\.?\s*:?\s*(\d{1,3}(?:[.,]\d{3}){1,2}|\d{1,9})\b")
RE_SERIE = re.compile(r"S[ÉE]RIE\s*:?\s*(\d{1,3})\b", re.IGNORECASE)
RE_DUPLICATA = re.compile(
    r"(?:([0-9]{1,3}(?:[/\-][0-9]{1,4})?[A-Z]?)\s+)?(\d{2}/\d{2}/\d{4})\s+(?:R\$\s*)?(\d{1,3}(?:\.\d{3})*,\d{2})"
)
RE_DUPLICATA_OCR = re.compile(
    r"(?:([0-9]{1,3}(?:[/\-][0-9]{1,4})?[A-Z]?)\s+)?(\d{2}/\d{2}/\d{4})\s+(?:R[$S]\s*)?"
    r"(\d{1,3}(?:\.\d{3})*,\d{2}|\d{1,6}\.\d{2}|\d{3,8})(?![\d,.])"
)
# Lote / fabricação / validade: buscados SÓ na descrição do item (medicamentos, alimentos)
RE_LOTE = re.compile(r"\bLOTE\s*:?\s*([A-Z0-9][A-Z0-9\-/.]*)", re.IGNORECASE)
RE_FABRICACAO = re.compile(
    r"(?:DT\.?\s*FAB\.?|FABRICA[ÇC][ÃA]O|\bFAB\.?)\s*[:;]?\s*(\d{2}/\d{2}/\d{4}|\d{2}/\d{4})", re.IGNORECASE
)
RE_VALIDADE = re.compile(
    r"\b(?:DT\.?\s*VAL\.?|VALIDADE|VENC(?:IMENTO)?\.?|VAL\.?)\s*[:;]?\s*(\d{2}/\d{2}/\d{4}|\d{2}/\d{4})",
    re.IGNORECASE,
)

PARADAS_TABELA = ("DADOS ADICIONAIS", "CALCULO DO ISSQN", "INFORMACOES COMPLEMENTARES", "RESERVADO AO FISCO")

# Marcadores para separar páginas da DANFE de anexos (boleto, comprovante)
RE_PAG_DANFE = re.compile(
    r"\bDANFE\b|DOCUMENTO AUXILIAR|NOTA FISCAL ELETR|NATUREZA DA OPERA|CALCULO DO IMPOSTO|"
    r"DESTINATARIO ?/ ?REMETENTE|CHAVE DE ACESSO"
)
# DANFE de verdade (NF-e). O PDF da NFS-e se chama DANFSe e também é "documento auxiliar"
RE_DANFE_FORTE = re.compile(r"\bDANFE\b|DOCUMENTO AUXILIAR DA NOTA FISCAL ELETRONICA(?! DE SERVIC)")
RE_PAG_NFSE = re.compile(
    r"NFS-?E\b|DANFSE|NOTA FISCAL (ELETRONICA )?DE (PRESTACAO DE )?SERVICOS?|PRESTADOR DE SERVICOS?|TOMADOR DE SERVICOS?|"
    r"\bTOMADOR\b|SERVICOS? DE (TELE)?COMUNICAC|PREFEITURA (MUNICIPAL|DO MUNICIPIO)|RPS\b"
)
RE_PAG_ANEXO = re.compile(
    r"RECIBO DO PAGADOR|COMPROVANTE (DE PAGAMENTO|PIX)|\bCOMPROVANTE\b.*\bPIX\b|FICHA DE COMPENSACAO|"
    r"AUTENTICACAO MECANICA|PAGAVEL PREFERENCIALMENTE|LOCAL DE PAGAMENTO|"
    r"\b\d{5}\.\d{5} \d{5}\.\d{6} \d{5}\.\d{6}\b"
)

TOLERANCIA = Decimal("0.02")
LIXO_OCR = "*|[](){}'\"“”‘’`;:"
AVISO_PDF = "Dados lidos do PDF (DANFE). Confira os valores; se possível envie também o XML."
AVISO_OCR = (
    "PDF escaneado: dados lidos por reconhecimento de texto (OCR). "
    "Confira os valores com a nota; se possível envie o XML."
)


def _norm(texto: str) -> str:
    """Maiúsculas e sem acentos, para comparar rótulos."""
    t = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in t if not unicodedata.combining(c)).upper()


def _brl(v) -> str:
    return "R$ " + f"{float(v):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _dec(v) -> Decimal | None:
    return None if v is None else Decimal(str(v)).quantize(Decimal("0.01"))


# ----------------------------------------------------------------- páginas
@dataclass
class Pagina:
    """Uma página já reduzida a palavras com posição, venha do PDF ou do OCR."""

    palavras: list[dict]
    texto: str
    verticais: list[dict] = field(default_factory=list)  # linhas verticais desenhadas
    ocr: bool = False
    chave_barras: str = ""

    @property
    def tolerancia(self) -> float:
        return 4.0 if self.ocr else 2.5

    @property
    def texto_norm(self) -> str:
        return _norm(self.texto)


def _pagina_pdf(page, texto: str) -> Pagina:
    return Pagina(
        palavras=page.extract_words(keep_blank_chars=False, use_text_flow=False, x_tolerance=1.5),
        texto=texto,
        verticais=[e for e in page.edges if e.get("orientation") == "v"],
    )


def _pagina_ocr(p: ocr.PaginaOCR) -> Pagina:
    return Pagina(palavras=p.palavras, texto=p.texto, ocr=True, chave_barras=p.chave_barras)


# ----------------------------------------------------------------- linhas de palavras
class Linha:
    def __init__(self, palavras: list[dict]):
        self.palavras = sorted(palavras, key=lambda w: w["x0"])
        # mediana: no OCR, uma "palavra" de ruído com caixa enorme não estica a linha
        self.top = statistics.median(w["top"] for w in palavras)
        self.bottom = statistics.median(w["bottom"] for w in palavras)
        self.texto = " ".join(w["text"] for w in self.palavras)
        self.texto_norm = " ".join(_norm(w["text"]) for w in self.palavras)


def _agrupar_linhas(palavras: list[dict], tolerancia: float = 2.5) -> list[Linha]:
    """Junta palavras na mesma altura. Compara o *centro* da palavra com o centro médio
    da linha, o que tolera o "degrau" de alguns pontos que o OCR produz numa mesma linha."""
    palavras = sorted(palavras, key=lambda w: (w["top"], w["x0"]))
    grupos: list[list[dict]] = []
    centros: list[float] = []
    for w in palavras:
        c = (w["top"] + w["bottom"]) / 2
        if grupos and abs(centros[-1] - c) <= tolerancia:
            grupos[-1].append(w)
            n = len(grupos[-1])
            centros[-1] += (c - centros[-1]) / n
        else:
            grupos.append([w])
            centros.append(c)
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


# Se o valor de um campo sumiu no scan, a "1ª linha abaixo" é o rótulo seguinte: descartar.
RE_EH_ROTULO = re.compile(
    r"^(ENDERECO|MUNICIPIO|BAIRRO|CEP|FONE|UF|INSCRICAO|CNPJ|DATA|HORA|NOME|RAZAO|VALOR|BASE|"
    r"CALCULO|TRANSPORTADOR|FATURA|DUPLICATA|CHAVE|PROTOCOLO|NATUREZA)\b"
)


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
    texto = " ".join(w["text"] for w in sel).strip()
    return "" if RE_EH_ROTULO.match(_norm(texto)) else texto


def _valor_abaixo(linhas, padrao: str) -> float | None:
    achado = _achar_rotulo(linhas, padrao)
    if not achado:
        return None
    ln, x0, x1 = achado
    # A célula do valor vai do início do rótulo até o início do rótulo seguinte na mesma
    # linha. O valor costuma estar alinhado à direita, longe do início do rótulo.
    seguintes = sorted(w["x0"] for w in ln.palavras if w["x0"] > x1 + 1)
    fim = x1
    for x in seguintes:  # palavras coladas ainda são deste rótulo ("... DA NOTA FISCAL")
        if x - fim > 6:
            break
        fim = next(w["x1"] for w in ln.palavras if w["x0"] == x)
    prox_rotulo = next((x for x in seguintes if x > fim + 1), float("inf"))
    for outra in linhas:
        if outra.top <= ln.bottom - 1 or outra.top > ln.bottom + 20:
            continue
        for w in outra.palavras:
            if w["x0"] < x0 - 3:  # começa antes do rótulo: é da célula da esquerda
                continue
            if w["x0"] >= prox_rotulo - 2:  # já é a célula da direita
                break
            # 1ª palavra da célula: se não for um valor, o campo ficou ilegível
            return _dinheiro(w["text"])
        if any(w["x1"] > x0 for w in outra.palavras):
            return None
    return None


def _dinheiro(t: str) -> float | None:
    t = t.strip(LIXO_OCR)
    if RE_DINHEIRO.match(t):
        return numero_br(t)
    if re.fullmatch(r"\d{1,6}\.\d{2}", t):  # "0.00" / "696.33": ponto decimal (OCR)
        return float(t)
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


def _itens_por_colunas(pag: Pagina, linhas: list[Linha]) -> list[dict]:
    """Tabela de itens fatiada pelas posições dos títulos das colunas (PDF digital)."""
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
        {round(e["x0"], 1) for e in pag.verticais if e["top"] <= fim_cab and e["bottom"] >= cab.top}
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


RE_NCM = re.compile(r"^\d{8}$")
RE_CFOP = re.compile(r"^[1-7]\d{3}$")
RE_UNIDADE = re.compile(r"^[A-Z]{1,6}\d{0,3}$")
RE_NUM_TOKEN = re.compile(r"^\d{1,3}(?:\.\d{3})*,\d{1,10}$|^\d+,\d{1,10}$|^\d+\.\d{3,4}$")


def _num_token(t: str) -> float | None:
    t = t.strip(LIXO_OCR)
    if not RE_NUM_TOKEN.match(t):
        return None
    if "," not in t:  # "1.0000" (quantidade com ponto decimal, comum em scans)
        return float(t)
    return numero_br(t)


def _itens_por_linha(linhas: list[Linha]) -> list[dict]:
    """Itens reconhecidos pela *estrutura da linha*, sem depender dos títulos das colunas.

    Usado no OCR (os títulos das colunas, em letra miúda, saem ilegíveis) e como
    reserva no PDF digital. Uma linha de item é:
    ``[código] descrição NCM(8 dígitos) [CST] CFOP UN quantidade v.unitário v.total ...``.
    Os três primeiros números depois da unidade são conferidos: quantidade × unitário ≈ total.
    Linhas seguintes, recuadas em relação ao código, são continuação da descrição
    (onde ficam lote, fabricação e validade de medicamentos).
    """
    inicio = next((i for i, ln in enumerate(linhas) if re.search(r"DADOS DOS? PRODUTOS?|DESCRI.*PRODUTO", ln.texto_norm)), -1)
    itens: list[dict] = []
    x_codigo = None  # onde começam as linhas de item (coluna do código)
    em_item = False
    for ln in linhas[inicio + 1 :]:
        if any(p in ln.texto_norm for p in PARADAS_TABELA):
            break
        tokens = [t.strip(LIXO_OCR) for t in ln.texto.replace("|", " ").split()]
        tokens = [t for t in tokens if t]
        i_ncm = next((i for i, t in enumerate(tokens) if i >= 1 and RE_NCM.match(t.replace(".", ""))), None)
        if i_ncm is not None and re.search(r"[A-Za-zÀ-ÿ]{2,}", " ".join(tokens[:i_ncm])):
            antes, depois = tokens[:i_ncm], tokens[i_ncm + 1 :]
            codigo = antes[0] if len(antes) > 1 and re.search(r"\d", antes[0]) else ""
            codigo = re.sub(r"^[lI](?=\d+$)", "", codigo)  # borda da tabela lida como "l"
            item = {
                "n_item": len(itens) + 1,
                "codigo": codigo,
                "descricao": " ".join(antes[1:] if codigo else antes),
                "ncm": tokens[i_ncm].replace(".", ""),
            }
            # CFOP: 4 dígitos logo depois do NCM (antes dele pode vir o CST, com 3)
            # (a borda da tabela às vezes vira um "1" grudado: "15102")
            # (antes do CFOP pode vir CST com 3 dígitos ou CSOSN com 4, como "0102": o CFOP começa com 1-7)
            i_cfop = next((i for i, t in enumerate(depois[:4]) if re.fullmatch(r"[1lI]?[1-7]\d{3}", t)
                           and not (len(t) == 4 and i + 1 < len(depois) and re.fullmatch(r"[1-7]\d{3}", depois[i + 1]))), None)
            if i_cfop is None:
                i_cfop = next((i for i, t in enumerate(depois[:4]) if re.fullmatch(r"[1lI]?\d{4}", t)), None)
            resto = depois[i_cfop + 1 :] if i_cfop is not None else depois
            if i_cfop is not None:
                item["cfop"] = depois[i_cfop][-4:]
            if resto and RE_UNIDADE.match(_norm(resto[0])):
                item["unidade"] = resto[0].upper()
                resto = resto[1:]
            # a quantidade pode vir inteira ("12"); os demais valores têm vírgula
            if resto and re.fullmatch(r"\d{1,6}", resto[0].strip(LIXO_OCR)):
                resto = [resto[0].strip(LIXO_OCR) + ",0", *resto[1:]]
            nums = [n for n in (_num_token(t) for t in resto) if n is not None]
            if len(nums) >= 3 and i_cfop is not None:
                qtd, unit, total = nums[0], nums[1], nums[2]
                if qtd and unit and abs(qtd * unit - total) > max(0.05, total * 0.01):
                    # 3º número não bate: procura o total entre os seguintes
                    total = next((n for n in nums[3:] if abs(qtd * unit - n) <= max(0.05, n * 0.01)), total)
                item.update(quantidade=qtd, valor_unitario=unit, valor_total=total)
            itens.append(item)
            x_codigo = ln.palavras[0]["x0"]
            em_item = True
        elif (
            em_item
            and x_codigo is not None
            and ln.palavras[0]["x0"] > x_codigo + 15
            and re.search(r"[A-Z]{3,}|\d{2}/\d{2}/\d{4}", ln.texto_norm)
        ):
            itens[-1]["descricao"] = f"{itens[-1]['descricao']} {ln.texto}".strip()
        elif em_item and len(tokens) == 1 and re.fullmatch(r"\d{3,14}", tokens[0]) and not itens[-1]["codigo"]:
            itens[-1]["codigo"] = tokens[0]  # código impresso um pouco abaixo da linha
        else:
            em_item = False
    for it in itens:
        it["descricao"] = " ".join(it["descricao"].split()).strip(" -|")
    return itens


def _ler_itens(pag: Pagina) -> list[dict]:
    """Tenta as duas leituras da tabela e fica com a mais completa (no empate: colunas
    no PDF digital, que traz mais campos; estrutura da linha no OCR)."""
    linhas = _agrupar_linhas(pag.palavras, pag.tolerancia)
    por_linha, por_colunas = _itens_por_linha(linhas), _itens_por_colunas(pag, linhas)
    preferida, outra = (por_linha, por_colunas) if pag.ocr else (por_colunas, por_linha)
    return outra if _itens_completos(outra) > _itens_completos(preferida) else preferida


def _lote_validade(item: dict) -> None:
    """Lote, fabricação e validade escritos na descrição (vários lotes → separados por " / ")."""
    desc = item.get("descricao") or ""
    for campo, rx in (("lote", RE_LOTE), ("data_fabricacao", RE_FABRICACAO), ("data_validade", RE_VALIDADE)):
        if item.get(campo):
            continue
        achados = list(dict.fromkeys(m.group(1).rstrip(".,;-") for m in rx.finditer(desc)))
        if campo == "lote":
            achados = [a for a in achados if not RE_DATA.fullmatch(a)]
        if achados:
            item[campo] = " / ".join(achados)


# ----------------------------------------------------------------- outros quadros
def _linhas_entre(linhas: list[Linha], inicio: str, fins: tuple[str, ...]) -> list[Linha]:
    achado = _achar_rotulo(linhas, inicio)
    if not achado:
        return []
    ln0 = achado[0]
    saida = []
    for ln in linhas:
        if ln.top <= ln0.top:
            continue
        if any(re.search(f, ln.texto_norm) for f in fins):
            break
        saida.append(ln)
    return saida


def _duplicatas(linhas: list[Linha], ocr_: bool = False) -> list[dict]:
    """Quadro "FATURA / DUPLICATA": número (opcional) + vencimento + valor.

    No OCR aceita também "696.33" e "69633" (separador perdido; centavos = 2 últimos
    dígitos). A soma é depois conferida com o total da nota.
    """
    bloco = _linhas_entre(
        linhas, r"FATURA|DUPLICATA", (r"CALCULO DO IMPOSTO", r"TRANSPORTADOR", r"DADOS DOS? PRODUTO")
    )
    texto = " ".join(ln.texto for ln in bloco)
    dups = []
    for m in (RE_DUPLICATA_OCR if ocr_ else RE_DUPLICATA).finditer(texto):
        venc = _data_iso(m.group(2))
        bruto = m.group(3)
        if "," in bruto:
            valor = numero_br(bruto)
        elif "." in bruto:
            valor = float(bruto)
        else:
            valor = int(bruto) / 100
        if venc:
            dups.append({"numero": (m.group(1) or "").strip(), "vencimento": venc[:10], "valor": valor})

    # Outro layout: uma linha só com as datas e, embaixo, uma linha só com os valores
    # ("18/01/2027 19/02/2027 22/03/2027" / "3.896,66 3.896,67 3.896,67"): junta na ordem.
    for a, b in zip(bloco, bloco[1:]):
        datas = RE_DATA.findall(a.texto)
        valores = RE_VALOR_TXT.findall(b.texto)
        if (len(datas) >= 2 and len(datas) == len(valores) > len(dups)
                and not re.search(r"[A-Za-z]{3,}", a.texto + b.texto)):
            dups = [
                {"numero": f"{i:03d}", "vencimento": f"{d[2]}-{d[1]}-{d[0]}", "valor": numero_br(v)}
                for i, (d, v) in enumerate(zip(datas, valores), 1)
            ]
    return dups


def _info_complementar(linhas: list[Linha]) -> str:
    achado = _achar_rotulo(linhas, r"INFORMACOES COMPLEMENTARES")
    if not achado:
        return ""
    ln0 = achado[0]
    fisco = _achar_rotulo([ln0], r"RESERVADO AO FISCO")
    limite_x = fisco[1] - 2 if fisco else float("inf")
    partes = []
    for ln in linhas:
        if ln.top <= ln0.bottom - 1:
            continue
        if re.search(r"^IMPRESSO EM|DATA E HORA DA IMPRESSAO", ln.texto_norm):
            break
        partes.extend(w["text"] for w in ln.palavras if w["x0"] < limite_x)
    return " ".join(partes).strip(" :-|")


def _cnpjs_validos(texto: str) -> list[str]:
    vistos = []
    for m in RE_CNPJ_TXT.finditer(texto):
        d = so_digitos(m.group(1))
        if cnpj_valido(d) and d not in vistos:
            vistos.append(d)
    return vistos


# ----------------------------------------------------------------- nota completa
def _data_iso(texto: str) -> str | None:
    m = RE_DATA.search(texto or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
    except ValueError:
        return None


def _chave_no_texto(texto: str, tolerante: bool = False) -> str | None:
    if tolerante:  # confusões típicas de OCR, só dentro de sequências de dígitos
        texto = re.sub(r"(?<=\d)[Oo](?=\d)|(?<=\d)[Il|](?=\d)", lambda m: "0" if m.group() in "Oo" else "1", texto)
    for m in RE_CHAVE.finditer(texto):
        chave = so_digitos(m.group(1))
        if chave_valida(chave):
            return chave
    # chave grudada em outros números ou com hífens ("35-2504-1042 8815 ..."): testa cada
    # janela de 44 dígitos da sequência e só aceita a que passa no dígito verificador
    # e tem UF e modelo (55/65) plausíveis
    for m in re.finditer(r"\d[\d .\-/]{42,90}\d", texto):
        dig = so_digitos(m.group())
        for seq in (dig, dig[::-1]):  # de trás para frente: página gerada rotacionada
            for i in range(len(seq) - 43):
                chave = seq[i : i + 44]
                if chave[20:22] in ("55", "65") and chave[:2] in UF_POR_CODIGO and chave_valida(chave):
                    return chave
    return None


def _chave_da_pagina(pag: Pagina) -> str | None:
    return _chave_no_texto(pag.texto) or pag.chave_barras or (pag.ocr and _chave_no_texto(pag.texto, True)) or None


def _eh_anexo(pag: Pagina) -> bool:
    """Boleto ou comprovante de pagamento anexado ao PDF (sem nenhum marcador de DANFE)."""
    t = pag.texto_norm
    return bool(RE_PAG_ANEXO.search(t)) and not RE_PAG_DANFE.search(t) and not _chave_da_pagina(pag)


def _conferir_totais(totais: dict, itens: list[dict], duplicatas: list[dict], avisos: list[str], ocr_: bool) -> None:
    """Confere os números da nota entre si; no OCR, corrige o total quando há prova."""
    total = _dec(totais.get("valor_total"))
    produtos = _dec(totais.get("valor_produtos"))

    soma_dup = None
    if duplicatas and all(d.get("valor") is not None for d in duplicatas):
        soma_dup = sum((_dec(d["valor"]) for d in duplicatas), Decimal("0"))

    # Total pela fórmula da NF-e: produtos + frete + seguro + outras + IPI + ST − desconto
    esperado = None
    if produtos is not None:
        esperado = produtos
        for k, sinal in (("valor_frete", 1), ("valor_seguro", 1), ("valor_outros", 1), ("valor_ipi", 1),
                         ("valor_icms_st", 1), ("valor_desconto", -1)):
            v = _dec(totais.get(k))
            if v is not None:
                esperado += sinal * v

    if ocr_ and esperado is not None and soma_dup is not None and abs(esperado - soma_dup) <= TOLERANCIA:
        if total is None or abs(total - esperado) > TOLERANCIA:
            avisos.append(
                f"Total da nota ilegível ou divergente no scan; usado {_brl(esperado)}, que bate com "
                "a soma dos produtos/impostos e com as duplicatas."
            )
            totais["valor_total"] = float(esperado)
            total = esperado

    if total is None:
        avisos.append("Não foi possível ler o VALOR TOTAL DA NOTA. Confira na nota original.")
        return
    if esperado is not None and abs(total - esperado) > TOLERANCIA:
        avisos.append(
            f"Valor total ({_brl(total)}) não bate com produtos + frete + impostos − desconto "
            f"({_brl(esperado)}). Confira os totais."
            + (" No scan, algum valor do quadro de impostos (frete, IPI...) pode ter ficado ilegível." if ocr_ else "")
        )
    if soma_dup is not None and abs(total - soma_dup) > TOLERANCIA:
        avisos.append(f"Soma das duplicatas ({_brl(soma_dup)}) difere do valor total ({_brl(total)}).")
    if itens and produtos is not None and all(it.get("valor_total") is not None for it in itens):
        soma = sum((_dec(it["valor_total"]) for it in itens), Decimal("0"))
        if abs(soma - produtos) > Decimal("0.05"):
            avisos.append(
                f"Soma dos itens lidos ({_brl(soma)}) difere do total de produtos ({_brl(produtos)}). Confira os itens."
            )


def _nome_no_quadro_emitente(linhas: list[Linha]) -> str:
    """Nome na 1ª linha com texto logo abaixo de "IDENTIFICAÇÃO DO EMITENTE" (parte esquerda,
    antes do quadro do DANFE/chave de acesso)."""
    achado = _achar_rotulo(linhas, r"IDENTIFICACAO DO EMITENTE")
    if not achado:
        return ""
    ln0, _, x1 = achado
    for ln in linhas:
        if ln.top <= ln0.bottom - 1 or ln.top > ln0.bottom + 70:
            continue
        # da esquerda para a direita, até o primeiro espaço grande (início do quadro da chave)
        palavras = []
        for w in ln.palavras:
            if palavras and (w["x0"] - palavras[-1]["x1"] > 20 or re.fullmatch(r"\d{4,}", w["text"])):
                break
            palavras.append(w)
        if not palavras or palavras[0]["x0"] > x1:
            continue
        texto = " ".join(w["text"] for w in palavras).strip(" -|")
        if len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", texto)) >= 2 and not re.search(
            r"DOCUMENTO|AUXILIAR|ENTRADA|SAIDA|CHAVE", _norm(texto)
        ):
            return texto
    return ""


def _ler_nota(paginas: list[Pagina], chave: str | None) -> dict:
    pag = paginas[0]
    eh_ocr = any(p.ocr for p in paginas)
    linhas = _agrupar_linhas(pag.palavras, pag.tolerancia)
    texto = pag.texto
    texto_corrido = " ".join(texto.split())
    texto_norm = _norm(texto_corrido)
    avisos = [AVISO_OCR if eh_ocr else AVISO_PDF]

    # Identificação: pela chave (certeza) ou, sem ela, pelo que está impresso
    if chave:
        info = decompor_chave(chave)
        emit_cnpj, numero, serie, modelo, uf = (info["emitente_cnpj"], info["numero"], info["serie"],
                                                info["modelo"], info["uf"])
        if pag.chave_barras == chave and not _chave_no_texto(texto):
            avisos.append("Chave de acesso lida pelo código de barras da DANFE.")
    else:
        m = RE_NUMERO_NF.search(texto_corrido)
        numero = str(int(so_digitos(m.group(1)))) if m else ""
        m = RE_SERIE.search(texto_corrido)
        serie = str(int(m.group(1))) if m else ""
        modelo, uf = "55", ""
        bloco_emit = _linhas_entre(linhas, r"IDENTIFICACAO DO EMITENTE|DANFE", (r"DESTINATARIO ?/ ?REMETENTE",))
        cands = _cnpjs_validos(" ".join(ln.texto for ln in bloco_emit))
        if not cands:
            # sem o quadro do emitente: o CNPJ válido que não é do destinatário nem da transportadora
            # (em alguns modelos o destinatário vem antes do emitente na ordem do texto)
            outros = set()
            for inicio, fins in ((r"DESTINATARIO ?/ ?REMETENTE", (r"CALCULO DO IMPOSTO", r"FATURA", r"DUPLICATA")),
                                 (r"TRANSPORTADOR", (r"DADOS DOS? PRODUTO", r"CALCULO DO ISSQN"))):
                outros |= set(_cnpjs_validos(" ".join(ln.texto for ln in _linhas_entre(linhas, inicio, fins))))
            cands = [c for c in _cnpjs_validos(texto_corrido) if c not in outros][:1]
        emit_cnpj = cands[-1] if cands else ""

    # Nome do emitente: canhoto "RECEBEMOS DE <EMITENTE> OS PRODUTOS..."
    emit_nome = ""
    m = re.search(r"RE[CG]E\w{1,3}MOS DE\s*:?\s+(.+?)\s+OS\s+PRODUTOS", texto_corrido, re.IGNORECASE)
    if m:
        emit_nome = m.group(1).strip()
    else:
        # sem canhoto: o nome costuma estar na mesma linha de "DANFE", à esquerda
        ln_danfe = next((ln for ln in linhas if re.search(r"\bDANFE\b", ln.texto_norm)), None)
        if ln_danfe:
            antes = ln_danfe.texto[: ln_danfe.texto_norm.find("DANFE")].strip(" -|")
            if (re.search(r"[A-Za-zÀ-ÿ]{2,}.*\s.*[A-Za-zÀ-ÿ]{2,}", antes) and not RE_EH_ROTULO.match(_norm(antes))
                    and not re.search(r"IDENTIFICACAO|EMITENTE|DOCUMENTO|AUXILIAR", _norm(antes))):
                emit_nome = antes
    if not emit_nome:
        emit_nome = _nome_no_quadro_emitente(linhas)

    data_emissao = _data_iso(_texto_abaixo(linhas, r"DATA (DA|DE) EMISSAO"))
    if not data_emissao:
        m = re.search(r"EMISS[ÃA]O\s*:?\s*(\d{2}/\d{2}/\d{4})", texto_corrido, re.IGNORECASE)
        data_emissao = _data_iso(m.group(1) if m else texto)

    # totais: só dentro do quadro "CÁLCULO DO IMPOSTO" (a fatura também tem "VALOR", "DESCONTO"...)
    imp = _linhas_entre(linhas, r"CALCULO DO IMPOSTO", (r"TRANSPORTADOR", r"DADOS DOS? PRODUTO")) or linhas
    valor_total = _valor_abaixo(imp, r"VALOR TOTAL DA NOTA|V\. ?TOTAL DA NOTA|VALOR TOTAL DA NF|TOTAL DA NOTA")
    if valor_total is None:
        # canhoto: "... VALOR TOTAL: R$ 321,46 ..."
        m = re.search(r"VALOR TOTAL(?! D[OAE])\s*:?\s*(?:R[$S])?\s*(\d{1,3}(?:\.\d{3})*,\d{2})", texto_norm)
        valor_total = numero_br(m.group(1)) if m else None
    valor_produtos = _valor_abaixo(imp, r"VALOR TOTAL DOS PRODUTOS|V\. ?TOTAL (DOS )?PRODUTOS|TOTAL (DOS )?PRODUTOS")

    protocolo = ""
    trecho_prot = _texto_abaixo(linhas, r"PROTOCOLO DE AUTORIZACAO", max_gap=40)
    mp = RE_PROTOCOLO.search(trecho_prot) if trecho_prot else None
    if mp:
        protocolo = mp.group(1)
    else:
        # outros modelos ("Dados da NF-e"): 15 dígitos seguidos da data e hora da autorização
        # (a data às vezes sai embaralhada no texto do PDF: "05//1/20/26")
        mp = re.search(r"(?<!\d)(\d{15})\s*-?\s*[\d/]{8,12}\s+\d{2}:\d{2}", texto_corrido)
        if mp:
            protocolo = mp.group(1)

    dest_nome = _texto_abaixo(linhas, r"NOME ?/? ?RAZAO SOCIAL")
    # o 2º "NOME/RAZÃO SOCIAL" costuma ser o do destinatário; o 1º pode ser do transportador
    dest_doc = ""
    bloco_dest = _linhas_entre(linhas, r"DESTINATARIO ?/? ?REMETENTE", (r"CALCULO DO IMPOSTO", r"FATURA", r"DUPLICATA"))
    if not bloco_dest:
        # sem o título do quadro: começa no 1º "NOME/RAZÃO SOCIAL" (o do destinatário vem antes
        # do da transportadora)
        nome = _achar_rotulo(linhas, r"NOME ?/? ?RAZAO SOCIAL")
        if nome:
            bloco_dest = []
            for ln in linhas:
                if ln.top < nome[0].top:
                    continue
                if ln is not nome[0] and re.search(r"CALCULO DO IMPOSTO|BASE DE CALC|FATURA|DUPLICATA", ln.texto_norm):
                    break
                bloco_dest.append(ln)
    if bloco_dest:
        dest_nome = _texto_abaixo(bloco_dest, r"NOME ?/? ?RAZAO SOCIAL") or dest_nome
        dest_doc = so_digitos(_texto_abaixo(bloco_dest, r"CNPJ ?/ ?CPF|CPF ?/ ?CNPJ"))
        if len(dest_doc) == 14 and not cnpj_valido(dest_doc):
            dest_doc = ""
        if not dest_doc:
            outros = [c for c in _cnpjs_validos(" ".join(ln.texto for ln in bloco_dest)) if c != emit_cnpj]
            if len(outros) == 1:
                dest_doc = outros[0]
    if eh_ocr and dest_nome:
        dest_nome = re.split(r"\s[_|\[]|\s\d{2}[.,]\d{3}", dest_nome)[0].strip()
    itens: list[dict] = []
    for p in paginas:
        itens.extend(_ler_itens(p))
    for i, it in enumerate(itens, 1):
        it["n_item"] = i
        _lote_validade(it)
    duplicatas = _duplicatas(linhas, eh_ocr)
    totais = {
        "base_icms": _valor_abaixo(imp, r"BASE DE CALC(\.|ULO)? DO ICMS(?! S)"),
        "valor_icms": _valor_abaixo(imp, r"VALOR DO ICMS(?! S)"),
        "valor_icms_st": _valor_abaixo(imp, r"VALOR DO ICMS (ST|SUBST)"),
        "valor_produtos": valor_produtos,
        "valor_frete": _valor_abaixo(imp, r"VALOR DO FRETE"),
        "valor_seguro": _valor_abaixo(imp, r"VALOR DO SEGURO"),
        "valor_desconto": _valor_abaixo(imp, r"\bDESCONTO"),
        "valor_ipi": _valor_abaixo(imp, r"VALOR (TOTAL )?DO IPI|VALOR TOTAL IPI"),
        "valor_outros": _valor_abaixo(imp, r"OUTRAS DESP"),
        "valor_total": valor_total,
    }
    if not chave:
        if not (numero and cnpj_valido(emit_cnpj)):
            raise ErroLeitura(
                "Não foi possível ler a chave de acesso nem o número e o CNPJ do emitente "
                "deste PDF (escaneado com pouca nitidez?). Envie o XML da nota ou um scan mais nítido."
            )
        avisos.append(
            "Chave de acesso ilegível: a nota foi identificada pelo CNPJ do emitente, série e número. "
            "Quando o XML chegar, os dados serão completados."
        )
        chave = chave_provisoria(emit_cnpj, serie, numero)

    return {
        "origem": "OCR" if eh_ocr else "PDF",
        "chave": chave,
        "numero": numero,
        "serie": serie,
        "modelo": modelo,
        "data_emissao": data_emissao,
        "data_saida_entrada": _data_iso(_texto_abaixo(linhas, r"DATA (DA|DE) SAIDA")),
        "natureza_operacao": _texto_abaixo(linhas, r"NATUREZA D[AE] OPERACAO", max_gap=8),
        "tipo_operacao": "",
        "emitente": {"cnpj_cpf": emit_cnpj, "nome": emit_nome, "uf": uf},
        "destinatario": {"cnpj_cpf": dest_doc, "nome": dest_nome},
        "totais": totais,
        "transporte": {},
        "duplicatas": duplicatas,
        "protocolo": protocolo,
        "situacao": "Autorizada (protocolo no DANFE)" if protocolo else "",
        "info_complementar": _info_complementar(linhas),
        "itens": itens,
        "avisos": avisos,
    }


def _finalizar(n: dict) -> dict:
    """Conferências feitas depois da leitura (e da 2ª leitura do OCR, se houve)."""
    eh_ocr = n["origem"] == "OCR"
    avisos = n["avisos"]
    if eh_ocr and not n["destinatario"].get("cnpj_cpf"):
        avisos.append("CNPJ do destinatário ilegível no scan.")
    if not n["itens"]:
        avisos.append("Não foi possível ler a tabela de produtos deste PDF.")
    elif eh_ocr:
        avisos.append("Itens lidos por OCR: confira código, quantidade e valores.")
        sem_valor = [str(i["n_item"]) for i in n["itens"] if i.get("valor_total") is None]
        if sem_valor:
            avisos.append(f"Valores ilegíveis no scan para o(s) item(ns) {', '.join(sem_valor)}.")
    _conferir_totais(n["totais"], n["itens"], n["duplicatas"], avisos, eh_ocr)
    return n


def _notas_das_paginas(paginas: list[Pagina]) -> tuple[list[dict], int]:
    anexos = [p for p in paginas if _eh_anexo(p)]
    paginas = [p for p in paginas if not _eh_anexo(p)] or paginas

    grupos: list[tuple[str | None, list[Pagina]]] = []
    for p in paginas:
        chave = _chave_da_pagina(p)
        if chave and (not grupos or grupos[-1][0] != chave):
            if grupos and grupos[-1][0] is None:  # páginas antes da 1ª chave
                grupos[-1] = (chave, grupos[-1][1] + [p])
            else:
                grupos.append((chave, [p]))
        elif grupos:
            grupos[-1][1].append(p)
        else:
            grupos.append((None, [p]))

    if grupos[0][0] is None:
        texto_todo = " ".join(p.texto_norm for p in paginas)
        if not RE_DANFE_FORTE.search(texto_todo) and RE_PAG_NFSE.search(texto_todo):
            raise NaoEhNota(
                "Este PDF é de uma nota de serviço (NFS-e). O sistema lê apenas notas de materiais (NF-e)."
            )
        if not any(RE_PAG_DANFE.search(p.texto_norm) for p in paginas):
            if anexos and len(anexos) == len(paginas):
                raise NaoEhNota("Este PDF parece ser um boleto ou comprovante de pagamento, não uma DANFE.")
            raise ErroLeitura("Não encontramos a chave de acesso (44 dígitos) neste PDF. Ele é mesmo uma DANFE?")
        if not paginas[0].ocr and not RE_DANFE_FORTE.search(texto_todo):
            raise ErroLeitura("Não encontramos a chave de acesso (44 dígitos) neste PDF.")
        # DANFE sem a chave em texto: segue com a chave provisória (CNPJ + série + número)
    return [_ler_nota(pags, chave) for chave, pags in grupos], len(anexos)


def _itens_completos(itens: list[dict]) -> tuple[int, int]:
    return sum(1 for i in itens if i.get("valor_total") is not None), len(itens)


def _incompleta(n: dict) -> bool:
    completos, total = _itens_completos(n["itens"])
    return (
        n["totais"].get("valor_total") is None
        or n["totais"].get("valor_produtos") is None
        or not total or completos < total
        or not n["destinatario"].get("cnpj_cpf")
        or not n["emitente"].get("nome")
        or not n["data_emissao"]
    )


def _completar(a: dict, b: dict) -> None:
    """Preenche o que faltou na 1ª leitura com o que a 2ª leu (nunca sobrescreve)."""
    for k in ("data_emissao", "data_saida_entrada", "natureza_operacao", "protocolo", "situacao", "info_complementar"):
        if not a.get(k) and b.get(k):
            a[k] = b[k]
    for grupo in ("emitente", "destinatario", "totais"):
        for k, v in b[grupo].items():
            if a[grupo].get(k) in (None, "") and v not in (None, ""):
                a[grupo][k] = v
    if not a["duplicatas"] and b["duplicatas"]:
        a["duplicatas"] = b["duplicatas"]
    base, outra = (b["itens"], a["itens"]) if _itens_completos(b["itens"]) > _itens_completos(a["itens"]) else (a["itens"], b["itens"])
    usados: set[int] = set()
    for it in base:  # item incompleto: completa com o mesmo item (mesmo NCM) da outra leitura
        if it.get("valor_total") is not None:
            continue
        par = next((j for j, o in enumerate(outra) if j not in usados and o.get("ncm") == it.get("ncm")), None)
        if par is not None:
            usados.add(par)
            for k, v in outra[par].items():
                if it.get(k) in (None, "") and v not in (None, ""):
                    it[k] = v
    a["itens"] = base


def _ler_escaneado(conteudo: bytes) -> tuple[list[dict], int]:
    pags1 = ocr.ler_paginas(conteudo)
    if sum(len(p.texto.strip()) for p in pags1) < 40:
        raise ErroLeitura("O scan está ilegível: o OCR não reconheceu texto. Envie o XML ou um scan mais nítido.")
    try:
        notas, anexos = _notas_das_paginas([_pagina_ocr(p) for p in pags1])
        erro = None
    except ErroLeitura as exc:
        notas, anexos, erro = None, 0, exc
    if notas is not None and not any(_incompleta(n) for n in notas):
        return notas, anexos

    # 2ª leitura com outro modo do Tesseract, só para completar o que faltou
    pags2 = ocr.ler_paginas(conteudo, psm=6, anteriores=pags1)
    try:
        notas2, anexos2 = _notas_das_paginas([_pagina_ocr(p) for p in pags2])
    except ErroLeitura:
        if notas is None:
            raise erro from None
        return notas, anexos
    if notas is None:
        return notas2, anexos2
    por_chave = {n["chave"]: n for n in notas2}
    for n in notas:
        if n["chave"] in por_chave:
            _completar(n, por_chave[n["chave"]])
    return notas, anexos


def ler_pdf(conteudo: bytes) -> list[dict]:
    try:
        pdf = pdfplumber.open(io.BytesIO(conteudo))
    except Exception as exc:  # noqa: BLE001 - pdfminer lança vários tipos
        raise ErroLeitura("O PDF está corrompido ou protegido por senha.") from exc

    with pdf:
        if len(pdf.pages) > 300:
            raise ErroLeitura("PDF com mais de 300 páginas. Divida o arquivo em partes menores.")
        textos = [(p.extract_text() or "") for p in pdf.pages]
        # fontes sem mapeamento de caracteres viram "(cid:12)": texto inútil, tratar como imagem
        def legivel(t: str) -> bool:
            letras = len(re.findall(r"[A-Za-zÀ-ÿ]", re.sub(r"\(cid:\d+\)", "", t)))
            return letras >= 20 and t.count("(cid:") < letras

        if any(legivel(t) for t in textos):
            paginas = [_pagina_pdf(p, t) for p, t in zip(pdf.pages, textos)]
        else:
            paginas = None

    if paginas is None:  # PDF escaneado: só imagem
        if not ocr.disponivel():
            raise ErroLeitura(
                "Este PDF é uma imagem digitalizada (sem texto) e a leitura por OCR não está "
                "instalada neste servidor. Envie o XML da nota."
            )
        if len(textos) > ocr.MAX_PAGINAS:
            raise ErroLeitura(f"PDF escaneado com mais de {ocr.MAX_PAGINAS} páginas. Divida o arquivo.")
        notas, anexos = _ler_escaneado(conteudo)
    else:
        notas, anexos = _notas_das_paginas(paginas)

    for n in notas:
        _finalizar(n)
    if anexos:
        notas[0]["avisos"].append(f"{anexos} página(s) de boleto/comprovante ignorada(s).")
    return notas
