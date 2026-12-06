import io

import pytest
from openpyxl import load_workbook

from app.excel import gerar_planilha
from app.parsers.common import ErroLeitura, NaoEhNota, chave_valida, decompor_chave
from app.parsers.danfe_pdf import ler_pdf
from app.parsers.nfe_xml import ler_xml
from tests.gerar_amostras import gerar_danfe_pdf, gerar_xml, montar_chave


def test_chave_valida():
    chave = montar_chave(numero=123)
    assert chave_valida(chave)
    errada = chave[:-1] + str((int(chave[-1]) + 1) % 10)
    assert not chave_valida(errada)
    info = decompor_chave(chave)
    assert info["numero"] == "123" and info["uf"] == "SP" and info["emitente_cnpj"] == "12345678000195"


def test_ler_xml_completo():
    chave, xml = gerar_xml(numero=10)
    d = ler_xml(xml)
    assert d["chave"] == chave
    assert d["numero"] == "10"
    assert d["emitente"]["nome"] == "CASA DE MATERIAIS EXEMPLO LTDA"
    assert d["destinatario"]["cnpj_cpf"] == "98765432000198"
    assert d["totais"]["valor_total"] == pytest.approx(3829.99)
    assert len(d["itens"]) == 3
    assert d["itens"][0]["ncm"] == "25232910"
    assert d["itens"][0]["icms_aliquota"] == 18.0
    assert d["situacao"].startswith("100")
    assert len(d["duplicatas"]) == 2
    assert d["avisos"] == []


def test_xml_sem_protocolo_gera_aviso():
    _, xml = gerar_xml(numero=11, com_protocolo=False)
    d = ler_xml(xml)
    assert any("protocolo" in a for a in d["avisos"])


def test_xml_evento_e_ignorado():
    xml = b'<?xml version="1.0"?><procEventoNFe xmlns="http://www.portalfiscal.inf.br/nfe"/>'
    with pytest.raises(NaoEhNota):
        ler_xml(xml)


def test_xml_corrompido():
    with pytest.raises(ErroLeitura):
        ler_xml(b"<nfeProc><NFe>")


def test_xml_xxe_bloqueado():
    xml = b"""<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>
    <NFe xmlns="http://www.portalfiscal.inf.br/nfe"><infNFe Id="NFe&e;"/></NFe>"""
    with pytest.raises(ErroLeitura):
        ler_xml(xml)


def test_ler_pdf_danfe():
    chave, pdf = gerar_danfe_pdf(numero=20)
    [d] = ler_pdf(pdf)
    assert d["chave"] == chave
    assert d["numero"] == "20"
    assert d["emitente"]["nome"] == "CASA DE MATERIAIS EXEMPLO LTDA"
    assert d["emitente"]["cnpj_cpf"] == "12345678000195"
    assert d["destinatario"]["nome"] == "CONSTRUTORA DESTINO S.A."
    assert d["natureza_operacao"] == "VENDA DE MERCADORIA"
    assert d["data_emissao"].startswith("2026-11-10")
    assert d["totais"]["valor_total"] == pytest.approx(3829.99)
    assert d["totais"]["valor_produtos"] == pytest.approx(3504.75)
    assert d["totais"]["valor_frete"] == pytest.approx(150.0)
    assert d["protocolo"] == "135260000000020"
    assert [i["codigo"] for i in d["itens"]] == ["CIM-50", "ARE-M3", "VER-10"]
    assert d["itens"][0]["quantidade"] == 40
    assert d["itens"][2]["valor_total"] == pytest.approx(1468.75)


def test_pdf_com_varias_danfes():
    _, pdf = gerar_danfe_pdf(numeros=[31, 32, 33])
    notas = ler_pdf(pdf)
    assert [n["numero"] for n in notas] == ["31", "32", "33"]
    assert all(len(n["itens"]) == 3 for n in notas)


def test_pdf_invalido():
    with pytest.raises(ErroLeitura):
        ler_pdf(b"isto nao e um pdf")


def test_planilha():
    notas = []
    for n in (1, 2):
        _, xml = gerar_xml(numero=n)
        d = ler_xml(xml)
        notas.append({"chave": d["chave"], "origem": "XML", "importado_por": "Teste", "importado_em": None, "dados": d})
    conteudo = gerar_planilha(notas, [{"arquivo": "a.xml", "status": "Lida", "mensagem": "ok"}])
    wb = load_workbook(io.BytesIO(conteudo))
    assert wb.sheetnames == ["Notas", "Itens", "Duplicatas (cobrança)", "Controle (#NFs#)", "Ocorrências"]
    assert wb["Notas"].max_row >= 3
    assert wb["Itens"].max_row == 1 + 6
    assert wb["Itens"]["H2"].value == "CIMENTO CP II-F-32 SACO 50KG"
    assert wb["Duplicatas (cobrança)"].max_row == 1 + 4
