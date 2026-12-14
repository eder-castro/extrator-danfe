"""Geração da planilha Excel."""
from __future__ import annotations

import io
from datetime import datetime, timedelta

from openpyxl import Workbook, load_workbook
from openpyxl.formula.translate import Translator
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .config import settings
from .parsers.common import eh_provisoria, formatar_cnpj_cpf, so_digitos

MOEDA = '"R$" #,##0.00'
QTD = "#,##0.0000"
PCT = '0.00"%"'
DATA = "DD/MM/YYYY"
DATAHORA = "DD/MM/YYYY HH:MM"

COR_CAB = PatternFill("solid", fgColor="1F4E78")
FONTE_CAB = Font(bold=True, color="FFFFFF")


def _dt(v):
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


def _chave(n) -> str:
    return "(ilegível no scan)" if eh_provisoria(n["chave"]) else n["chave"]


def _pagamento(d: dict) -> str:
    """Ex.: "À vista - Dinheiro", "A prazo - Boleto bancário"."""
    partes = []
    for p in d.get("pagamentos") or []:
        quando = {True: "À vista", False: "A prazo"}.get(p.get("a_vista"), "")
        partes.append(" - ".join(x for x in (quando, p.get("forma") or "") if x))
    return "; ".join(dict.fromkeys(x for x in partes if x))


def _num(v):
    return float(v) if isinstance(v, (int, float)) else None


# (título, função que extrai o valor, formato, largura)
COLS_NOTAS = [
    ("Chave de acesso", lambda n, d: _chave(n), "@", 47),
    ("Número", lambda n, d: int(d["numero"]) if str(d.get("numero", "")).isdigit() else d.get("numero"), "0", 10),
    ("Série", lambda n, d: d.get("serie"), None, 6),
    ("Modelo", lambda n, d: d.get("modelo"), None, 7),
    ("Data emissão", lambda n, d: _dt(d.get("data_emissao")), DATA, 12),
    ("Data saída/entrada", lambda n, d: _dt(d.get("data_saida_entrada")), DATA, 12),
    ("Natureza da operação", lambda n, d: d.get("natureza_operacao"), None, 30),
    ("Tipo", lambda n, d: d.get("tipo_operacao"), None, 9),
    ("CNPJ/CPF emitente", lambda n, d: formatar_cnpj_cpf(d["emitente"].get("cnpj_cpf", "")), None, 20),
    ("Emitente (fornecedor)", lambda n, d: d["emitente"].get("nome"), None, 38),
    ("Nome fantasia", lambda n, d: d["emitente"].get("fantasia"), None, 22),
    ("IE emitente", lambda n, d: d["emitente"].get("ie"), "@", 15),
    ("Município emitente", lambda n, d: d["emitente"].get("municipio"), None, 18),
    ("UF emitente", lambda n, d: d["emitente"].get("uf"), None, 5),
    ("CNPJ/CPF destinatário", lambda n, d: formatar_cnpj_cpf(d["destinatario"].get("cnpj_cpf", "")), None, 20),
    ("Destinatário", lambda n, d: d["destinatario"].get("nome"), None, 34),
    ("UF destinatário", lambda n, d: d["destinatario"].get("uf"), None, 5),
    ("Qtd. itens", lambda n, d: len(d.get("itens") or []), "0", 8),
    ("Valor produtos", lambda n, d: _num(d["totais"].get("valor_produtos")), MOEDA, 14),
    ("Frete", lambda n, d: _num(d["totais"].get("valor_frete")), MOEDA, 12),
    ("Seguro", lambda n, d: _num(d["totais"].get("valor_seguro")), MOEDA, 12),
    ("Desconto", lambda n, d: _num(d["totais"].get("valor_desconto")), MOEDA, 12),
    ("Outras despesas", lambda n, d: _num(d["totais"].get("valor_outros")), MOEDA, 12),
    ("Base ICMS", lambda n, d: _num(d["totais"].get("base_icms")), MOEDA, 14),
    ("Valor ICMS", lambda n, d: _num(d["totais"].get("valor_icms")), MOEDA, 12),
    ("Base ICMS ST", lambda n, d: _num(d["totais"].get("base_icms_st")), MOEDA, 12),
    ("Valor ICMS ST", lambda n, d: _num(d["totais"].get("valor_icms_st")), MOEDA, 12),
    ("Valor IPI", lambda n, d: _num(d["totais"].get("valor_ipi")), MOEDA, 12),
    ("Valor PIS", lambda n, d: _num(d["totais"].get("valor_pis")), MOEDA, 12),
    ("Valor COFINS", lambda n, d: _num(d["totais"].get("valor_cofins")), MOEDA, 12),
    ("VALOR TOTAL DA NOTA", lambda n, d: _num(d["totais"].get("valor_total")), MOEDA, 16),
    ("IBS", lambda n, d: _num(d["totais"].get("valor_ibs")), MOEDA, 10),
    ("CBS", lambda n, d: _num(d["totais"].get("valor_cbs")), MOEDA, 10),
    ("Total c/ IBS e CBS", lambda n, d: _num(d["totais"].get("valor_total_com_ibs_cbs")), MOEDA, 14),
    ("Pagamento", lambda n, d: _pagamento(d), None, 22),
    ("Modalidade frete", lambda n, d: (d.get("transporte") or {}).get("modalidade_frete"), None, 18),
    ("Transportadora", lambda n, d: (d.get("transporte") or {}).get("transportadora_nome"), None, 26),
    ("Peso bruto (kg)", lambda n, d: _num((d.get("transporte") or {}).get("peso_bruto")), "#,##0.000", 11),
    ("Pedido de compra", lambda n, d: d.get("pedido_compra"), "@", 14),
    ("Contrato", lambda n, d: d.get("contrato"), "@", 14),
    ("Arquivo(s) de origem", lambda n, d: " | ".join(n.get("arquivos") or []), None, 30),
    ("Protocolo", lambda n, d: d.get("protocolo"), "@", 17),
    ("Situação SEFAZ", lambda n, d: d.get("situacao"), None, 28),
    ("Informações complementares", lambda n, d: d.get("info_complementar"), None, 50),
    ("Lido de", lambda n, d: n["origem"], None, 8),
    ("Avisos", lambda n, d: " ".join(d.get("avisos") or []), None, 50),
    ("Importado por", lambda n, d: n["importado_por"], None, 22),
    ("Importado em", lambda n, d: n["importado_em"], DATAHORA, 16),
]

COLS_ITENS = [
    ("Chave de acesso", lambda n, d, i: _chave(n), "@", 47),
    ("Nº nota", lambda n, d, i: int(d["numero"]) if str(d.get("numero", "")).isdigit() else d.get("numero"), "0", 9),
    ("Data emissão", lambda n, d, i: _dt(d.get("data_emissao")), DATA, 12),
    ("CNPJ emitente", lambda n, d, i: formatar_cnpj_cpf(d["emitente"].get("cnpj_cpf", "")), None, 20),
    ("Emitente (fornecedor)", lambda n, d, i: d["emitente"].get("nome"), None, 34),
    ("Item", lambda n, d, i: i.get("n_item"), "0", 6),
    ("Código produto", lambda n, d, i: i.get("codigo"), "@", 16),
    ("Descrição", lambda n, d, i: i.get("descricao"), None, 50),
    ("NCM", lambda n, d, i: i.get("ncm"), "@", 11),
    ("CEST", lambda n, d, i: i.get("cest"), "@", 9),
    ("CFOP", lambda n, d, i: i.get("cfop"), "@", 7),
    ("Unidade", lambda n, d, i: i.get("unidade"), None, 8),
    ("Quantidade", lambda n, d, i: _num(i.get("quantidade")), QTD, 12),
    ("Valor unitário", lambda n, d, i: _num(i.get("valor_unitario")), '"R$" #,##0.0000', 14),
    ("Valor total", lambda n, d, i: _num(i.get("valor_total")), MOEDA, 14),
    ("Lote", lambda n, d, i: i.get("lote"), "@", 14),
    ("Fabricação", lambda n, d, i: i.get("data_fabricacao"), "@", 11),
    ("Validade", lambda n, d, i: i.get("data_validade"), "@", 11),
    ("Desconto", lambda n, d, i: _num(i.get("valor_desconto")), MOEDA, 11),
    ("Frete", lambda n, d, i: _num(i.get("valor_frete")), MOEDA, 11),
    ("EAN/GTIN", lambda n, d, i: i.get("ean"), "@", 15),
    ("Origem", lambda n, d, i: i.get("icms_origem"), None, 7),
    ("CST/CSOSN ICMS", lambda n, d, i: i.get("icms_cst") or i.get("cst"), "@", 9),
    ("Base ICMS", lambda n, d, i: _num(i.get("icms_base")), MOEDA, 12),
    ("Alíq. ICMS", lambda n, d, i: _num(i.get("icms_aliquota")), PCT, 9),
    ("Valor ICMS", lambda n, d, i: _num(i.get("icms_valor")), MOEDA, 11),
    ("Valor ICMS ST", lambda n, d, i: _num(i.get("icms_st_valor")), MOEDA, 11),
    ("Alíq. IPI", lambda n, d, i: _num(i.get("ipi_aliquota")), PCT, 8),
    ("Valor IPI", lambda n, d, i: _num(i.get("ipi_valor")), MOEDA, 11),
    ("Valor PIS", lambda n, d, i: _num(i.get("pis_valor")), MOEDA, 10),
    ("Valor COFINS", lambda n, d, i: _num(i.get("cofins_valor")), MOEDA, 10),
    ("Valor IBS", lambda n, d, i: _num(i.get("ibs_valor")), MOEDA, 10),
    ("Valor CBS", lambda n, d, i: _num(i.get("cbs_valor")), MOEDA, 10),
    ("Pedido", lambda n, d, i: i.get("pedido"), "@", 12),
    ("Info. adicional produto", lambda n, d, i: i.get("info_adicional"), None, 30),
    ("Lido de", lambda n, d, i: n["origem"], None, 8),
]


def _cabecalho(ws, colunas) -> None:
    for c, col in enumerate(colunas, 1):
        cel = ws.cell(row=1, column=c, value=col[0])
        cel.fill = COR_CAB
        cel.font = FONTE_CAB
        cel.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = col[3]
    ws.row_dimensions[1].height = 32
    ws.freeze_panes = "A2"


def _finalizar_aba(ws, ncols: int, nlinhas: int) -> None:
    ws.auto_filter.ref = f"A1:{get_column_letter(ncols)}{max(nlinhas, 1)}"


def _escrever(ws, linha: int, valores: list, colunas) -> None:
    for c, (v, col) in enumerate(zip(valores, colunas), 1):
        if isinstance(v, str):
            v = v.replace("\x00", "")[:32000]
        cel = ws.cell(row=linha, column=c, value=v if v != "" else None)
        if col[2]:
            cel.number_format = col[2]


# ------------------------------------------------------------ aba no formato da planilha de controle
# Mesmos nomes e mesma ordem das colunas K..Z da aba "#NFs#" da planilha de controle
# (de "Envio Pgto." a "Observação"), para conferir e copiar sem redigitar.
CNPJ_NUM = "00000000000000"


def _int(v):
    v = str(v or "").strip()
    return int(v) if v.isdigit() else (v or None)


def _vencimento(d: dict) -> tuple[datetime | None, str]:
    dups = sorted(_dt(x.get("vencimento")) for x in d.get("duplicatas") or [] if _dt(x.get("vencimento")))
    if dups:
        obs = f"{len(dups)} parcelas: " + ", ".join(f"{x:%d/%m/%Y}" for x in dups) if len(dups) > 1 else ""
        return dups[0], obs
    emissao = _dt(d.get("data_emissao"))
    if not emissao:
        return None, ""
    pags = d.get("pagamentos") or []
    if pags and all(p.get("a_vista") for p in pags):
        formas = ", ".join(dict.fromkeys(p.get("forma") for p in pags if p.get("forma")))
        return emissao.replace(hour=0, minute=0, second=0, microsecond=0), "Pago à vista" + (f" ({formas})" if formas else "")
    venc = emissao.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=settings.vencimento_dias)
    if venc.weekday() >= 5:  # sábado/domingo -> segunda
        venc += timedelta(days=7 - venc.weekday())
    return venc, f"Vencimento estimado (emissão + {settings.vencimento_dias} dias)"


def _linha_controle(n: dict) -> list:
    d = n["dados"]
    emissao = _dt(d.get("data_emissao"))
    receb = n.get("importado_em")
    receb = receb.replace(hour=0, minute=0, second=0, microsecond=0) if isinstance(receb, datetime) else None
    venc, obs = _vencimento(d)
    if n["origem"] == "OCR":
        obs = "; ".join(x for x in (obs, "lida de PDF escaneado: conferir") if x)
    dest = so_digitos(d["destinatario"].get("cnpj_cpf", ""))
    emit = so_digitos(d["emitente"].get("cnpj_cpf", ""))
    return [
        None,                                              # Envio Pgto.
        settings.empresas.get(dest),                       # Emp
        int(dest) if dest else None,                       # ERP2 (CNPJ do tomador/destinatário)
        None,                                              # RC
        _int(d.get("contrato")),                           # ID do Ctr
        _int(d.get("pedido_compra")),                      # Pedido
        int(emit) if emit else None,                       # CNPJ (fornecedor)
        d["emitente"].get("nome"),                         # Razão Social
        _int(d.get("numero")),                             # NF
        emissao.replace(hour=0, minute=0, second=0) if emissao else None,  # Data NF
        receb,                                             # Data Receb. NF
        (receb - emissao.replace(hour=0, minute=0, second=0)).days if receb and emissao else None,
        None,                                              # Qtde dias na Gestão
        venc,                                              # Dt Venc
        _num(d["totais"].get("valor_total")),              # Valor NF
        obs or None,                                       # Observação
    ]


COLS_CONTROLE = [
    ("Envio Pgto.", None, DATA, 11), ("Emp", None, None, 7), ("ERP2", None, CNPJ_NUM, 16),
    ("RC", None, None, 10), ("ID do Ctr", None, "0", 12), ("Pedido", None, "0", 12),
    ("CNPJ", None, CNPJ_NUM, 16), ("Razão Social", None, None, 34), ("NF", None, "0", 10),
    ("Data NF", None, DATA, 11), ("Data Receb. NF", None, DATA, 11), ("Emissão x Receb", None, "0", 9),
    ("Qtde dias na Gestão", None, None, 9), ("Dt Venc", None, DATA, 11), ("Valor NF", None, MOEDA, 14),
    ("Observação", None, None, 40),
]


# ------------------------------------------------------------ colunas do usuário
NOMES_NOTAS = {c[0] for c in COLS_NOTAS}


def _id_linha(chave, cnpj, numero) -> list[tuple]:
    ids = []
    if chave and not str(chave).startswith("("):
        ids.append(("c", str(chave)))
    if cnpj and numero not in (None, ""):
        ids.append(("n", so_digitos(str(cnpj)), str(numero)))
    return ids


def ler_colunas_extras(conteudo: bytes | None) -> dict:
    """Colunas que o usuário acrescentou à aba Notas de uma planilha gerada antes.

    Retorna ``{"colunas": [(titulo, largura)], "valores": {id_da_nota: {titulo: (valor, formato, celula)}}}``.
    A nota é reconhecida pela chave de acesso ou, sem ela, por CNPJ do emitente + número.
    """
    vazio = {"colunas": [], "valores": {}}
    if not conteudo:
        return vazio
    try:
        wb = load_workbook(io.BytesIO(conteudo))
    except Exception:  # noqa: BLE001 - arquivo corrompido ou não é xlsx
        return vazio
    if "Notas" not in wb.sheetnames:
        return vazio
    ws = wb["Notas"]
    cab = {c.value: c.column for c in ws[1] if isinstance(c.value, str) and c.value.strip()}
    extras = [t for t in cab if t not in NOMES_NOTAS]
    if not extras or "Chave de acesso" not in cab:
        return vazio
    colunas = [(t, ws.column_dimensions[get_column_letter(cab[t])].width or 16) for t in extras]
    valores: dict = {}
    for linha in ws.iter_rows(min_row=2):
        def v(titulo):
            col = cab.get(titulo)
            return linha[col - 1].value if col and col <= len(linha) else None

        ids = _id_linha(v("Chave de acesso"), v("CNPJ/CPF emitente"), v("Número"))
        if not ids:
            continue
        dados = {}
        for t in extras:
            if cab[t] > len(linha):
                continue
            cel = linha[cab[t] - 1]
            if cel.value not in (None, ""):
                dados[t] = (cel.value, cel.number_format, cel.coordinate)
        if dados:
            for i in ids:
                valores.setdefault(i, dados)
    return {"colunas": colunas, "valores": valores}


def gerar_planilha(
    notas: list[dict], ocorrencias: list[dict] | None = None, leia_me: list[str] | None = None,
    extras: dict | None = None,
) -> bytes:
    """``notas``: dicts com chave, origem, importado_por, importado_em, dados(dict).

    ``ocorrencias``: dicts com arquivo, status, mensagem.
    ``extras``: colunas do usuário a manter (ver ``ler_colunas_extras``).
    """
    wb = Workbook()
    ws_n = wb.active
    ws_n.title = "Notas"
    _cabecalho(ws_n, COLS_NOTAS)

    ws_i = wb.create_sheet("Itens")
    _cabecalho(ws_i, COLS_ITENS)

    ws_d = wb.create_sheet("Duplicatas (cobrança)")
    cols_dup = [
        ("Chave de acesso", None, "@", 47),
        ("Nº nota", None, None, 9),
        ("Emitente", None, None, 34),
        ("Nº duplicata", None, "@", 12),
        ("Vencimento", None, DATA, 12),
        ("Valor", None, MOEDA, 14),
    ]
    _cabecalho(ws_d, cols_dup)

    extras = extras or {"colunas": [], "valores": {}}
    base_extra = len(COLS_NOTAS) + 1
    for k, (titulo, largura) in enumerate(extras["colunas"]):
        cel = ws_n.cell(row=1, column=base_extra + k, value=titulo)
        cel.fill = PatternFill("solid", fgColor="7A5C00")  # cor diferente: coluna sua
        cel.font = FONTE_CAB
        cel.alignment = Alignment(vertical="center", wrap_text=True)
        ws_n.column_dimensions[get_column_letter(base_extra + k)].width = largura

    li_n = li_i = li_d = 1
    notas = sorted(notas, key=lambda n: (n["dados"].get("data_emissao") or "", n["chave"]))
    for n in notas:
        d = n["dados"]
        d.setdefault("emitente", {})
        d.setdefault("destinatario", {})
        d.setdefault("totais", {})
        li_n += 1
        _escrever(ws_n, li_n, [f(n, d) for _, f, *_ in COLS_NOTAS], COLS_NOTAS)
        if extras["colunas"]:
            ids = _id_linha(_chave(n), d["emitente"].get("cnpj_cpf"), d.get("numero"))
            meus = next((extras["valores"][i] for i in ids if i in extras["valores"]), {})
            for k, (titulo, _) in enumerate(extras["colunas"]):
                if titulo not in meus:
                    continue
                valor, formato, origem = meus[titulo]
                cel = ws_n.cell(row=li_n, column=base_extra + k)
                if isinstance(valor, str) and valor.startswith("="):
                    # a linha da nota pode ter mudado: ajusta as referências da fórmula
                    valor = Translator(valor, origin=origem).translate_formula(cel.coordinate)
                cel.value = valor
                cel.number_format = formato
        for item in d.get("itens") or []:
            li_i += 1
            _escrever(ws_i, li_i, [f(n, d, item) for _, f, *_ in COLS_ITENS], COLS_ITENS)
        for dup in d.get("duplicatas") or []:
            li_d += 1
            _escrever(
                ws_d,
                li_d,
                [_chave(n), d.get("numero"), d["emitente"].get("nome"), dup.get("numero"),
                 _dt(dup.get("vencimento")), _num(dup.get("valor"))],
                cols_dup,
            )

    # Linha de total na aba Notas
    if li_n > 1:
        idx_total = next(i for i, c in enumerate(COLS_NOTAS, 1) if c[0] == "VALOR TOTAL DA NOTA")
        letra = get_column_letter(idx_total)
        ws_n.cell(row=li_n + 2, column=idx_total - 1, value="TOTAL").font = Font(bold=True)
        cel = ws_n.cell(row=li_n + 2, column=idx_total, value=f"=SUBTOTAL(9,{letra}2:{letra}{li_n})")
        cel.number_format = MOEDA
        cel.font = Font(bold=True)

    _finalizar_aba(ws_n, len(COLS_NOTAS) + len(extras["colunas"]), li_n)
    _finalizar_aba(ws_i, len(COLS_ITENS), li_i)
    _finalizar_aba(ws_d, len(cols_dup), li_d)

    ws_c = wb.create_sheet("Controle (#NFs#)")
    _cabecalho(ws_c, COLS_CONTROLE)
    for li, n in enumerate(notas, 2):
        _escrever(ws_c, li, _linha_controle(n), COLS_CONTROLE)
    _finalizar_aba(ws_c, len(COLS_CONTROLE), len(notas) + 1)

    if ocorrencias is not None:
        ws_o = wb.create_sheet("Ocorrências")
        cols_o = [("Arquivo", None, None, 50), ("Resultado", None, None, 14), ("Detalhes", None, None, 110)]
        _cabecalho(ws_o, cols_o)
        for li, o in enumerate(ocorrencias, 2):
            _escrever(ws_o, li, [o["arquivo"], o["status"], o["mensagem"]], cols_o)
            ws_o.cell(row=li, column=3).alignment = Alignment(wrap_text=True, vertical="top")
        _finalizar_aba(ws_o, len(cols_o), len(ocorrencias) + 1)

    if leia_me:
        ws_l = wb.create_sheet("Leia-me")
        ws_l.column_dimensions["A"].width = 100
        for li, texto in enumerate(leia_me, 1):
            cel = ws_l.cell(row=li, column=1, value=texto)
            if texto.startswith("ATENÇÃO"):
                cel.font = Font(bold=True, color="B3261E")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
