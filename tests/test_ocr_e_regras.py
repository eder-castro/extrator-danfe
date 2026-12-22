"""Ideias trazidas dos projetos anteriores: OCR, duplicatas, boleto, lote/validade,
conferência de totais, chave provisória, cadastro de fornecedor e colunas do usuário."""
import io

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from reportlab.pdfgen import canvas

from app import processing
from app.db import Nota, SessionLocal, Usuario
from app.excel import gerar_planilha, ler_colunas_extras
from app.main import app
from app.parsers import danfe_pdf, ocr
from app.parsers.common import (
    ErroLeitura,
    NaoEhNota,
    chave_provisoria,
    chave_provisoria_de,
    cnpj_valido,
    eh_provisoria,
)
from app.parsers.danfe_pdf import ler_pdf
from app.parsers.nfe_xml import ler_xml
from tests.gerar_amostras import escanear, gerar_danfe_pdf, gerar_xml, montar_chave

precisa_ocr = pytest.mark.skipif(not ocr.disponivel(), reason="Tesseract não instalado")


@pytest.fixture(scope="module")
def banco():
    with TestClient(app):
        with SessionLocal() as s:
            u = Usuario(oid="dev:regras@teste", nome="Regras", email="regras@teste")
            s.add(u)
            s.commit()
            yield u.id


# ------------------------------------------------------------------ regras simples
def test_cnpj_valido():
    assert cnpj_valido("12345678000195")
    assert not cnpj_valido("12345678000196")
    assert not cnpj_valido("11111111111111")
    assert not cnpj_valido("1234")


def test_chave_provisoria_bate_com_a_real():
    chave = montar_chave(cnpj="12345678000195", serie=1, numero=4567)
    assert chave_provisoria_de(chave) == chave_provisoria("12345678000195", "1", "4567")
    assert eh_provisoria(chave_provisoria_de(chave)) and not eh_provisoria(chave)


def test_lote_fabricacao_validade_na_descricao():
    item = {"descricao": "AMOXICILINA 50ML LOTE: AB123 FAB: 01/2025 VAL: 31/12/2027 - LOTE: CD456 VAL; 30/06/2028"}
    danfe_pdf._lote_validade(item)
    assert item["lote"] == "AB123 / CD456"
    assert item["data_fabricacao"] == "01/2025"
    assert item["data_validade"] == "31/12/2027 / 30/06/2028"
    sem = {"descricao": "CIMENTO CP II SACO 50KG"}
    danfe_pdf._lote_validade(sem)
    assert "lote" not in sem


def test_xml_rastro_vira_lote_e_validade():
    _, xml = gerar_xml(numero=60)
    rastro = (b"<rastro><nLote>L-77</nLote><qLote>40</qLote><dFab>2025-03-01</dFab>"
              b"<dVal>2027-02-28</dVal></rastro></prod>")
    xml = xml.replace(b"</prod>", rastro, 1)
    it = ler_xml(xml)["itens"][0]
    assert (it["lote"], it["data_fabricacao"], it["data_validade"]) == ("L-77", "01/03/2025", "28/02/2027")


def test_conferencia_de_totais():
    avisos = []
    totais = {"valor_produtos": 100.0, "valor_frete": 10.0, "valor_total": 120.0}
    danfe_pdf._conferir_totais(totais, [], [{"valor": 60.0}, {"valor": 60.0}], avisos, False)
    assert any("não bate com produtos" in a for a in avisos)
    assert not any("duplicatas" in a for a in avisos)

    # no OCR, total ilegível: usa o valor que bate com a fórmula E com as duplicatas
    avisos = []
    totais = {"valor_produtos": 100.0, "valor_frete": 10.0, "valor_total": None}
    danfe_pdf._conferir_totais(totais, [], [{"valor": 55.0}, {"valor": 55.0}], avisos, True)
    assert totais["valor_total"] == 110.0 and "bate com" in avisos[0]


# ------------------------------------------------------------------ PDF digital
def test_pdf_com_duplicatas_info_e_boleto_anexo():
    chave, pdf = gerar_danfe_pdf(numero=61, duplicatas=2, boleto=True)
    [n] = ler_pdf(pdf)
    assert n["chave"] == chave
    assert [d["vencimento"] for d in n["duplicatas"]] == ["2026-12-10", "2026-12-11"]
    assert sum(d["valor"] for d in n["duplicatas"]) == pytest.approx(n["totais"]["valor_total"])
    assert "PEDIDO DE COMPRA 450061" in n["info_complementar"]
    assert any("boleto/comprovante ignorada" in a for a in n["avisos"])
    assert not any("difere" in a or "não bate" in a for a in n["avisos"])


def test_pdf_so_com_boleto():
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(40, 800, "FICHA DE COMPENSAÇÃO - LOCAL DE PAGAMENTO: PAGÁVEL PREFERENCIALMENTE EM QUALQUER BANCO")
    c.drawString(40, 780, "00190.00009 01234.567891 23456.789012 1 99990000012345   BENEFICIÁRIO: FULANO")
    c.save()
    with pytest.raises(NaoEhNota):
        ler_pdf(buf.getvalue())


def test_pdf_escaneado_sem_ocr(monkeypatch):
    monkeypatch.setattr(ocr, "disponivel", lambda: False)
    _, pdf = gerar_danfe_pdf(numero=62)
    with pytest.raises(ErroLeitura, match="envie o XML|Envie o XML"):
        ler_pdf(escanear(pdf, dpi=72))


# ------------------------------------------------------------------ OCR
@precisa_ocr
def test_ocr_le_scan_com_codigo_de_barras():
    chave, pdf = gerar_danfe_pdf(numero=63, duplicatas=2, codigo_barras=True, boleto=True)
    [n] = ler_pdf(escanear(pdf))
    assert n["origem"] == "OCR"
    assert n["chave"] == chave
    assert n["totais"]["valor_total"] == pytest.approx(3829.99)
    assert n["destinatario"]["cnpj_cpf"] == "98765432000198"
    assert [i["ncm"] for i in n["itens"]] == ["25232910", "25059000", "72142000"]
    assert sum(i["valor_total"] or 0 for i in n["itens"]) == pytest.approx(3504.75)
    assert len(n["duplicatas"]) == 2
    assert any("OCR" in a for a in n["avisos"])


@precisa_ocr
def test_ocr_pagina_de_cabeca_para_baixo():
    chave, pdf = gerar_danfe_pdf(numero=64, codigo_barras=True)
    [n] = ler_pdf(escanear(pdf, girar=180))
    assert n["chave"] == chave and n["totais"]["valor_total"] == pytest.approx(3829.99)


# ------------------------------------------------------------------ gravação
def _dados_ocr_sem_chave(numero: int) -> dict:
    return {
        "origem": "OCR", "chave": chave_provisoria("12345678000195", "1", str(numero)),
        "numero": str(numero), "serie": "1", "data_emissao": None,
        "emitente": {"cnpj_cpf": "12345678000195", "nome": ""}, "destinatario": {},
        "totais": {"valor_total": 10.0}, "itens": [], "avisos": [],
    }


def test_scan_sem_chave_e_depois_o_xml(banco):
    nota, res = processing._gravar_nota(_dados_ocr_sem_chave(65), banco)
    assert res == "nova" and eh_provisoria(nota.chave)
    # o nome do fornecedor ilegível foi completado por outra nota do mesmo CNPJ? (ainda não há)
    chave, xml = gerar_xml(numero=65)
    nota2, res2 = processing._gravar_nota(ler_xml(xml), banco)
    assert res2 == "atualizada" and nota2.id == nota.id and nota2.chave == chave and nota2.origem == "XML"
    with SessionLocal() as s:
        assert s.query(Nota).filter(Nota.numero == "65").count() == 1


def test_xml_primeiro_e_depois_scan_sem_chave(banco):
    _, xml = gerar_xml(numero=66)
    processing._gravar_nota(ler_xml(xml), banco)
    nota, res = processing._gravar_nota(_dados_ocr_sem_chave(66), banco)
    assert res == "duplicada" and nota.origem == "XML"


def test_ocr_nao_sobrescreve_pdf_e_nome_vem_do_cadastro(banco):
    chave, pdf = gerar_danfe_pdf(numero=67)
    [d] = ler_pdf(pdf)
    processing._gravar_nota(d, banco)
    pior = dict(d, origem="OCR", emitente={"cnpj_cpf": d["emitente"]["cnpj_cpf"], "nome": ""}, avisos=[])
    nota, res = processing._gravar_nota(pior, banco)
    assert res == "duplicada" and nota.origem == "PDF"
    assert pior["emitente"]["nome"] == "CASA DE MATERIAIS EXEMPLO LTDA"
    assert any("mesmo CNPJ" in a for a in pior["avisos"])


# ------------------------------------------------------------------ colunas do usuário
def _nota(numero: int, data: str) -> dict:
    d = ler_xml(gerar_xml(numero=numero)[1])
    d["data_emissao"] = data
    return {"chave": d["chave"], "origem": "XML", "importado_por": "X", "importado_em": None, "dados": d}


def test_colunas_do_usuario_sao_mantidas():
    a, b = _nota(70, "2026-11-05T10:00:00"), _nota(71, "2026-11-20T10:00:00")
    wb = load_workbook(io.BytesIO(gerar_planilha([a, b])))
    ws = wb["Notas"]
    col = ws.max_column + 1
    ws.cell(row=1, column=col, value="Pago em")
    ws.cell(row=1, column=col + 1, value="Dobro")
    linha_b = next(r for r in range(2, ws.max_row + 1) if ws.cell(row=r, column=2).value == 71)
    ws.cell(row=linha_b, column=col, value="15/12/2026")
    ws.cell(row=linha_b, column=col + 1, value=f"=B{linha_b}*2")
    buf = io.BytesIO()
    wb.save(buf)

    # chega uma nota mais antiga: a nota 71 muda de linha
    c = _nota(72, "2026-10-01T10:00:00")
    novo = load_workbook(io.BytesIO(gerar_planilha([a, b, c], extras=ler_colunas_extras(buf.getvalue()))))["Notas"]
    cab = [x.value for x in novo[1]]
    assert cab[-2:] == ["Pago em", "Dobro"]
    nova_linha = next(r for r in range(2, novo.max_row + 1) if novo.cell(row=r, column=2).value == 71)
    assert nova_linha != linha_b
    assert novo.cell(row=nova_linha, column=len(cab) - 1).value == "15/12/2026"
    assert novo.cell(row=nova_linha, column=len(cab)).value == f"=B{nova_linha}*2"
    outra = next(r for r in range(2, novo.max_row + 1) if novo.cell(row=r, column=2).value == 72)
    assert novo.cell(row=outra, column=len(cab) - 1).value is None


def test_sem_planilha_anterior():
    assert ler_colunas_extras(None) == {"colunas": [], "valores": {}}
    assert ler_colunas_extras(b"nao e xlsx") == {"colunas": [], "valores": {}}


# ------------------------------------------------------------------ pedido e contrato
def test_pedido_e_contrato_pelos_prefixos():
    from app.parsers.referencias import completar_pedido_e_contrato

    d = {
        "pedido_compra": "",
        "info_complementar": "REF. PEDIDO 4500012345 CONTRATO Nº 4700098765 - OBRA 12. TEL 4500123",
        "itens": [{"descricao": "SERVICO PEDIDO 4300011111", "pedido": ""}, {"descricao": "X 45001234567"}],
    }
    completar_pedido_e_contrato(d)
    assert d["pedido_compra"] == "4500012345 / 4300011111"  # 11 dígitos e 7 dígitos não contam
    assert d["contrato"] == "4700098765"

    xml = {"pedido_compra": "PC-77", "contrato": "CT-1", "info_complementar": "4500123456"}
    completar_pedido_e_contrato(xml)
    assert (xml["pedido_compra"], xml["contrato"]) == ("PC-77", "CT-1")  # o campo próprio prevalece


# ------------------------------------------------------------------ aba no formato do controle
def test_aba_controle_no_formato_da_planilha_de_controle(monkeypatch):
    from datetime import datetime

    from app.config import settings

    monkeypatch.setattr(settings, "empresas", {"98765432000198": "CB"})
    com_dup = _nota(80, "2026-11-05T10:00:00")  # XML com 2 duplicatas
    com_dup["importado_em"] = datetime(2026, 11, 9, 15, 0)
    com_dup["dados"]["contrato"] = "4700012345"
    sem_dup = _nota(81, "2026-11-06T10:00:00")  # 06/11 + 28 dias = 04/12 (sexta)
    sem_dup["dados"]["duplicatas"] = []
    sabado = _nota(82, "2026-11-07T10:00:00")  # 07/11 + 28 = 05/12 (sábado) -> 07/12 (segunda)
    sabado["dados"]["duplicatas"] = []
    sabado["origem"] = "OCR"
    ws = load_workbook(io.BytesIO(gerar_planilha([com_dup, sem_dup, sabado])))["Controle (#NFs#)"]
    cab = [c.value for c in ws[1]]
    assert cab[:2] == ["Envio Pgto.", "Emp"] and cab[-3:] == ["Dt Venc", "Valor NF", "Observação"]
    linhas = {ws.cell(row=r, column=cab.index("NF") + 1).value: [c.value for c in ws[r]] for r in range(2, ws.max_row + 1)}
    v = dict(zip(cab, linhas[80]))
    assert v["Emp"] == "CB" and v["ERP2"] == 98765432000198 and v["CNPJ"] == 12345678000195
    assert v["ID do Ctr"] == 4700012345 and v["Data Receb. NF"] == datetime(2026, 11, 9)
    assert v["Emissão x Receb"] == 4 and v["Valor NF"] == pytest.approx(3829.99)
    assert v["Dt Venc"] == min(datetime.fromisoformat(d["vencimento"]) for d in com_dup["dados"]["duplicatas"])
    assert "2 parcelas" in v["Observação"]
    assert dict(zip(cab, linhas[81]))["Dt Venc"] == datetime(2026, 12, 4)
    s = dict(zip(cab, linhas[82]))
    assert s["Dt Venc"] == datetime(2026, 12, 7) and "estimado" in s["Observação"] and "escaneado" in s["Observação"]


@pytest.mark.parametrize("xml", [
    b"<xmlNfpse><numeroAEDF>1</numeroAEDF><numeroSerie>2</numeroSerie></xmlNfpse>",
    b"<RetornoConsulta><Cabecalho/><NFe/></RetornoConsulta>",
    b"<NFe><Assinatura>x</Assinatura><ChaveNFe><NumeroNFe>1</NumeroNFe></ChaveNFe></NFe>",
    b"<nfe><NotaFiscal/></nfe>",
    b"<ConsultarNfseResposta><ListaNfse/></ConsultarNfseResposta>",
    b"<CompNfse><Nfse/></CompNfse>",
    b"<Nfse><InfNfse/></Nfse>",
])
def test_nfse_e_reconhecida_e_recusada_com_mensagem_clara(xml):
    with pytest.raises(NaoEhNota, match="nota de serviço"):
        ler_xml(xml)


# ------------------------------------------------------------------ casos vistos em notas reais
def test_chave_com_hifens_grudada_em_outros_numeros():
    chave = montar_chave(numero=4321)
    texto = f"Chave: 12-{chave[:4]}-{chave[4:8]} " + " ".join(chave[i:i + 4] for i in range(8, 44, 4)) + " 99"
    assert danfe_pdf._chave_no_texto(texto) == chave


def _linhas(*textos):
    palavras = []
    for y, texto in enumerate(textos):
        x = 10
        for t in texto.split():
            palavras.append({"text": t, "x0": x, "x1": x + 5 * len(t), "top": 100 + 12 * y, "bottom": 108 + 12 * y})
            x += 5 * len(t) + 4
    return danfe_pdf._agrupar_linhas(palavras)


def test_item_com_csosn_e_quantidade_inteira():
    linhas = _linhas(
        "DADOS DOS PRODUTOS / SERVIÇOS",
        "ABC12-34 PARAFUSO SEXTAVADO 25MM 73181500 0102 5102 UNI 12 10,50 126,00 0,00 0,00 0,00",
    )
    [it] = danfe_pdf._itens_por_linha(linhas)
    assert (it["cfop"], it["unidade"], it["quantidade"], it["valor_unitario"], it["valor_total"]) == (
        "5102", "UNI", 12.0, 10.5, 126.0)


def test_pdf_de_nfse_e_recusado_com_mensagem_clara():
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for y, t in enumerate(["PREFEITURA MUNICIPAL DE EXEMPLO", "NOTA FISCAL ELETRÔNICA DE SERVIÇOS - NFS-e",
                           "PRESTADOR DE SERVIÇOS: EMPRESA X", "TOMADOR DE SERVIÇOS: EMPRESA Y",
                           "VALOR TOTAL DA NOTA R$ 1.000,00"]):
        c.drawString(40, 800 - 20 * y, t)
    c.save()
    with pytest.raises(NaoEhNota, match="nota de serviço"):
        ler_pdf(buf.getvalue())


def test_numero_com_ponto_e_chave_invertida():
    assert danfe_pdf.RE_NUMERO_NF.search("NF-e N°. 12.345 SÉRIE 1").group(1) == "12.345"
    chave = montar_chave(numero=77)
    assert danfe_pdf._chave_no_texto(" ".join(chave[::-1][i:i + 4] for i in range(0, 44, 4))) == chave


def test_nota_de_telecomunicacao_e_servico():
    assert danfe_pdf.RE_PAG_NFSE.search("NOTA FISCAL DE SERVICOS DE TELECOMUNICACAO DADOS DO TOMADOR")
    assert not danfe_pdf.RE_PAG_NFSE.search("DANFE DESTINATARIO / REMETENTE CALCULO DO ISSQN")


# ------------------------------------------------------------------ reforma tributária e pagamento
def _xml_2026(numero: int) -> bytes:
    """NF-e no layout de 2026: IBS/CBS, forma de pagamento à vista e nItem como elemento."""
    _, xml = gerar_xml(numero=numero)
    xml = xml.replace(b'<det nItem="1">', b"<det><nItem>1</nItem>", 1)
    xml = xml.replace(
        b"</imposto>",
        b"<IBSCBS><CST>000</CST><cClassTrib>000001</cClassTrib><gIBSCBS><vBC>83.34</vBC>"
        b"<vIBS>0.08</vIBS><gCBS><pCBS>0.9000</pCBS><vCBS>0.75</vCBS></gCBS></gIBSCBS></IBSCBS></imposto>", 1)
    xml = xml.replace(
        b"</ICMSTot></total>",
        b"</ICMSTot><IBSCBSTot><vBCIBSCBS>83.34</vBCIBSCBS><gIBS><vIBS>0.08</vIBS></gIBS>"
        b"<gCBS><vCBS>0.75</vCBS></gCBS></IBSCBSTot><vNFTot>3830.82</vNFTot></total>", 1)
    xml = xml.replace(b"<cobr>", b"<pag><detPag><indPag>0</indPag><tPag>01</tPag><vPag>3829.99</vPag></detPag></pag><cobr>", 1)
    return xml


def test_xml_2026_ibs_cbs_pagamento_e_nitem_elemento():
    d = ler_xml(_xml_2026(90))
    assert d["itens"][0]["n_item"] == 1
    assert (d["itens"][0]["ibs_valor"], d["itens"][0]["cbs_valor"]) == (0.08, 0.75)
    t = d["totais"]
    assert (t["valor_ibs"], t["valor_cbs"], t["valor_total_com_ibs_cbs"]) == (0.08, 0.75, 3830.82)
    assert d["pagamentos"] == [{"forma": "Dinheiro", "a_vista": True, "valor": 3829.99}]


def test_controle_pagamento_a_vista_vence_na_emissao():
    from datetime import datetime

    d = ler_xml(_xml_2026(91))
    d["duplicatas"] = []
    n = {"chave": d["chave"], "origem": "XML", "importado_por": "x", "importado_em": None, "dados": d}
    wb = load_workbook(io.BytesIO(gerar_planilha([n])))
    notas = dict(zip([c.value for c in wb["Notas"][1]], [c.value for c in wb["Notas"][2]]))
    assert notas["Pagamento"] == "À vista - Dinheiro" and notas["Total c/ IBS e CBS"] == 3830.82
    ctl = dict(zip([c.value for c in wb["Controle (#NFs#)"][1]], [c.value for c in wb["Controle (#NFs#)"][2]]))
    emissao = datetime.fromisoformat(d["data_emissao"]).replace(hour=0, minute=0, second=0)
    assert ctl["Dt Venc"] == emissao and ctl["Observação"] == "Pago à vista (Dinheiro)"


def test_nome_no_quadro_do_emitente_e_protocolo_em_dados_da_nfe():
    linhas = _linhas(
        "IDENTIFICAÇÃO DO EMITENTE",
        "DISTRIBUIDORA EXEMPLO DE PRODUTOS LTDA",
        "RUA DAS FLORES, 100",
    )
    assert danfe_pdf._nome_no_quadro_emitente(linhas) == "DISTRIBUIDORA EXEMPLO DE PRODUTOS LTDA"
    import re
    texto = "Dados da NF-e VENDAS 135264190071903 05//1/20/26 11:11:56 Inscrição"
    assert re.search(r"(?<!\d)(\d{15})\s*-?\s*[\d/]{8,12}\s+\d{2}:\d{2}", texto).group(1) == "135264190071903"


def test_duplicatas_com_datas_numa_linha_e_valores_na_de_baixo():
    linhas = _linhas(
        "FATURA/DUPLICATA",
        "18/01/2027 19/02/2027 22/03/2027",
        "3.896,66 3.896,67 3.896,67",
        "CÁLCULO DO IMPOSTO",
    )
    dups = danfe_pdf._duplicatas(linhas)
    assert [d["vencimento"] for d in dups] == ["2027-01-18", "2027-02-19", "2027-03-22"]
    assert [d["valor"] for d in dups] == [3896.66, 3896.67, 3896.67]
