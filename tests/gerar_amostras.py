"""Gera arquivos de exemplo (XML de NF-e e DANFE em PDF) para testes e demonstração.

Uso:  python -m tests.gerar_amostras [pasta_destino]
Os dados são fictícios.
"""
from __future__ import annotations

import sys
from pathlib import Path

NS = "http://www.portalfiscal.inf.br/nfe"


def calcular_dv(chave43: str) -> str:
    pesos = [2, 3, 4, 5, 6, 7, 8, 9]
    soma = sum(int(d) * pesos[i % 8] for i, d in enumerate(reversed(chave43)))
    resto = soma % 11
    return str(0 if resto < 2 else 11 - resto)


def montar_chave(uf="35", aamm="2611", cnpj="12345678000195", mod="55", serie=1, numero=1, codigo="12345678"):
    base = f"{uf}{aamm}{cnpj}{mod}{serie:03d}{numero:09d}1{codigo}"
    return base + calcular_dv(base)


ITENS_PADRAO = [
    ("CIM-50", "CIMENTO CP II-F-32 SACO 50KG", "25232910", "5102", "SC", 40, 32.90),
    ("ARE-M3", "AREIA MEDIA LAVADA", "25059000", "5102", "M3", 6, 120.00),
    ("VER-10", "VERGALHAO CA-50 10MM BARRA 12M", "72142000", "5102", "BR", 25, 58.75),
]


def gerar_xml(numero=1, cnpj="12345678000195", emitente="CASA DE MATERIAIS EXEMPLO LTDA", itens=None,
              com_protocolo=True, data="2026-11-10") -> tuple[str, bytes]:
    itens = itens or ITENS_PADRAO
    chave = montar_chave(cnpj=cnpj, numero=numero)
    dets = []
    total_prod = 0.0
    total_icms = 0.0
    total_ipi = 0.0
    for i, (cod, desc, ncm, cfop, un, q, vu) in enumerate(itens, 1):
        vp = round(q * vu, 2)
        icms = round(vp * 0.18, 2)
        ipi = round(vp * 0.05, 2)
        total_prod += vp
        total_icms += icms
        total_ipi += ipi
        dets.append(f"""
      <det nItem="{i}">
        <prod><cProd>{cod}</cProd><cEAN>SEM GTIN</cEAN><xProd>{desc}</xProd><NCM>{ncm}</NCM>
          <CFOP>{cfop}</CFOP><uCom>{un}</uCom><qCom>{q:.4f}</qCom><vUnCom>{vu:.10f}</vUnCom>
          <vProd>{vp:.2f}</vProd><cEANTrib>SEM GTIN</cEANTrib><uTrib>{un}</uTrib><qTrib>{q:.4f}</qTrib>
          <vUnTrib>{vu:.10f}</vUnTrib><indTot>1</indTot><xPed>PC-2026-0{numero}</xPed></prod>
        <imposto>
          <ICMS><ICMS00><orig>0</orig><CST>00</CST><modBC>3</modBC><vBC>{vp:.2f}</vBC><pICMS>18.00</pICMS><vICMS>{icms:.2f}</vICMS></ICMS00></ICMS>
          <IPI><cEnq>999</cEnq><IPITrib><CST>50</CST><vBC>{vp:.2f}</vBC><pIPI>5.00</pIPI><vIPI>{ipi:.2f}</vIPI></IPITrib></IPI>
          <PIS><PISAliq><CST>01</CST><vBC>{vp:.2f}</vBC><pPIS>1.65</pPIS><vPIS>{vp * 0.0165:.2f}</vPIS></PISAliq></PIS>
          <COFINS><COFINSAliq><CST>01</CST><vBC>{vp:.2f}</vBC><pCOFINS>7.60</pCOFINS><vCOFINS>{vp * 0.076:.2f}</vCOFINS></COFINSAliq></COFINS>
        </imposto>
      </det>""")
    frete = 150.0
    vnf = round(total_prod + total_ipi + frete, 2)
    prot = f"""
  <protNFe versao="4.00"><infProt><tpAmb>1</tpAmb><verAplic>SP_NFE_PL009</verAplic><chNFe>{chave}</chNFe>
    <dhRecbto>{data}T10:31:00-03:00</dhRecbto><nProt>135260000{numero:06d}</nProt><cStat>100</cStat>
    <xMotivo>Autorizado o uso da NF-e</xMotivo></infProt></protNFe>""" if com_protocolo else ""
    nfe = f"""<NFe xmlns="{NS}"><infNFe Id="NFe{chave}" versao="4.00">
    <ide><cUF>35</cUF><cNF>12345678</cNF><natOp>VENDA DE MERCADORIA</natOp><mod>55</mod><serie>1</serie>
      <nNF>{numero}</nNF><dhEmi>{data}T10:30:00-03:00</dhEmi><dhSaiEnt>{data}T14:00:00-03:00</dhSaiEnt>
      <tpNF>1</tpNF><idDest>1</idDest><cMunFG>3550308</cMunFG><tpImp>1</tpImp><tpEmis>1</tpEmis>
      <cDV>{chave[-1]}</cDV><tpAmb>1</tpAmb><finNFe>1</finNFe><indFinal>0</indFinal><indPres>1</indPres><procEmi>0</procEmi><verProc>1.0</verProc></ide>
    <emit><CNPJ>{cnpj}</CNPJ><xNome>{emitente}</xNome><xFant>MATERIAIS EXEMPLO</xFant>
      <enderEmit><xLgr>RUA DAS OBRAS</xLgr><nro>100</nro><xBairro>CENTRO</xBairro><cMun>3550308</cMun>
      <xMun>SAO PAULO</xMun><UF>SP</UF><CEP>01001000</CEP><cPais>1058</cPais><xPais>BRASIL</xPais><fone>1133334444</fone></enderEmit>
      <IE>123456789110</IE><CRT>3</CRT></emit>
    <dest><CNPJ>98765432000198</CNPJ><xNome>CONSTRUTORA DESTINO S.A.</xNome>
      <enderDest><xLgr>AV. PRINCIPAL</xLgr><nro>2000</nro><xBairro>JARDIM</xBairro><cMun>3509502</cMun>
      <xMun>CAMPINAS</xMun><UF>SP</UF><CEP>13010000</CEP></enderDest><indIEDest>1</indIEDest><IE>987654321000</IE>
      <email>compras@construtora.example</email></dest>
    {"".join(dets)}
    <total><ICMSTot><vBC>{total_prod:.2f}</vBC><vICMS>{total_icms:.2f}</vICMS><vICMSDeson>0.00</vICMSDeson>
      <vFCP>0.00</vFCP><vBCST>0.00</vBCST><vST>0.00</vST><vFCPST>0.00</vFCPST><vFCPSTRet>0.00</vFCPSTRet>
      <vProd>{total_prod:.2f}</vProd><vFrete>{frete:.2f}</vFrete><vSeg>0.00</vSeg><vDesc>0.00</vDesc><vII>0.00</vII>
      <vIPI>{total_ipi:.2f}</vIPI><vIPIDevol>0.00</vIPIDevol><vPIS>0.00</vPIS><vCOFINS>0.00</vCOFINS>
      <vOutro>0.00</vOutro><vNF>{vnf:.2f}</vNF></ICMSTot></total>
    <transp><modFrete>0</modFrete><transporta><CNPJ>11222333000181</CNPJ><xNome>TRANSPORTES RAPIDOS LTDA</xNome></transporta>
      <vol><qVol>12</qVol><pesoL>2850.000</pesoL><pesoB>2900.000</pesoB></vol></transp>
    <cobr><fat><nFat>{numero}</nFat><vOrig>{vnf:.2f}</vOrig><vLiq>{vnf:.2f}</vLiq></fat>
      <dup><nDup>001</nDup><dVenc>2026-12-10</dVenc><vDup>{vnf / 2:.2f}</vDup></dup>
      <dup><nDup>002</nDup><dVenc>2027-01-10</dVenc><vDup>{vnf - round(vnf / 2, 2):.2f}</vDup></dup></cobr>
    <pag><detPag><tPag>15</tPag><vPag>{vnf:.2f}</vPag></detPag></pag>
    <infAdic><infCpl>PEDIDO PC-2026-0{numero}. ENTREGAR NA OBRA.</infCpl></infAdic>
  </infNFe></NFe>"""
    xml = f'<?xml version="1.0" encoding="UTF-8"?><nfeProc xmlns="{NS}" versao="4.00">{nfe}{prot}</nfeProc>'
    return chave, xml.encode("utf-8")


def _brl(v: float) -> str:
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def gerar_danfe_pdf(numero=2, cnpj="12345678000195", emitente="CASA DE MATERIAIS EXEMPLO LTDA",
                    itens=None, numeros: list[int] | None = None, duplicatas: int = 0,
                    codigo_barras: bool = False, boleto: bool = False) -> tuple[str, bytes]:
    """Desenha um DANFE simplificado no layout padrão (rótulos pequenos sobre valores em caixas)."""
    import io

    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    itens = itens or ITENS_PADRAO
    chave = montar_chave(cnpj=cnpj, numero=numero)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    W, H = A4
    m = 20

    def caixa(x, y, w, h, rotulo, valor="", alinhar="esq", tam=8):
        c.rect(x, y, w, h)
        c.setFont("Helvetica", 5.5)
        c.drawString(x + 2, y + h - 7, rotulo)
        c.setFont("Helvetica", tam)
        if alinhar == "dir":
            c.drawRightString(x + w - 3, y + 3, valor)
        else:
            c.drawString(x + 3, y + 3, valor)

    chaves = []
    for numero in (numeros or [numero]):
        chave = montar_chave(cnpj=cnpj, numero=numero)
        chaves.append(chave)
        y = H - m - 30
        c.rect(m, y, W - 2 * m - 90, 30)
        c.setFont("Helvetica", 6)
        c.drawString(m + 3, y + 20, f"RECEBEMOS DE {emitente} OS PRODUTOS E/OU SERVIÇOS CONSTANTES DA NOTA FISCAL ELETRÔNICA INDICADA ABAIXO")
        c.rect(W - m - 90, y, 90, 30)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(W - m - 80, y + 17, "NF-e")
        c.setFont("Helvetica", 8)
        c.drawString(W - m - 80, y + 6, f"Nº {numero:09d}"[:4] + f"{numero:09d}")

        y -= 80
        c.rect(m, y, 230, 75)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(m + 5, y + 55, emitente)
        c.setFont("Helvetica", 7)
        c.drawString(m + 5, y + 43, "RUA DAS OBRAS, 100 - CENTRO - SAO PAULO/SP")
        c.rect(m + 230, y, 90, 75)
        c.setFont("Helvetica-Bold", 12)
        c.drawString(m + 255, y + 58, "DANFE")
        c.setFont("Helvetica", 6)
        c.drawString(m + 235, y + 48, "0 - ENTRADA  1 - SAÍDA")
        c.drawString(m + 235, y + 30, f"Nº {numero:09d}  SÉRIE 001")
        xk = m + 320
        wk = W - m - xk
        caixa(xk, y + 25, wk, 25, "CHAVE DE ACESSO", " ".join(chave[i:i + 4] for i in range(0, 44, 4)), tam=7.5)
        c.setFont("Helvetica", 6)
        c.drawString(xk + 3, y + 8, "Consulta de autenticidade no portal nacional da NF-e")
        if codigo_barras:
            from reportlab.graphics.barcode import code128

            bc = code128.Code128(chave, barHeight=22, barWidth=0.62)
            bc.drawOn(c, xk + (wk - bc.width) / 2, y + 51)

        y -= 22
        caixa(m, y, 320, 22, "NATUREZA DA OPERAÇÃO", "VENDA DE MERCADORIA")
        caixa(m + 320, y, W - 2 * m - 320, 22, "PROTOCOLO DE AUTORIZAÇÃO DE USO", f"135260000{numero:06d} 10/11/2026 10:31:00")
        y -= 22
        caixa(m, y, 185, 22, "INSCRIÇÃO ESTADUAL", "123456789110")
        caixa(m + 185, y, 185, 22, "INSCRIÇÃO ESTADUAL DO SUBST. TRIBUT.", "")
        caixa(m + 370, y, W - 2 * m - 370, 22, "CNPJ", "12.345.678/0001-95")

        y -= 14
        c.setFont("Helvetica-Bold", 6.5)
        c.drawString(m, y + 4, "DESTINATÁRIO / REMETENTE")
        y -= 22
        caixa(m, y, 330, 22, "NOME / RAZÃO SOCIAL", "CONSTRUTORA DESTINO S.A.")
        caixa(m + 330, y, 120, 22, "CNPJ / CPF", "98.765.432/0001-98")
        caixa(m + 450, y, W - 2 * m - 450, 22, "DATA DA EMISSÃO", "10/11/2026")
        y -= 22
        caixa(m, y, 330, 22, "ENDEREÇO", "AV. PRINCIPAL, 2000")
        caixa(m + 330, y, 120, 22, "MUNICÍPIO", "CAMPINAS")
        caixa(m + 450, y, W - 2 * m - 450, 22, "DATA DA SAÍDA/ENTRADA", "10/11/2026")

        total_prod = sum(round(q * vu, 2) for *_, q, vu in itens)
        icms = round(total_prod * 0.18, 2)
        ipi = round(total_prod * 0.05, 2)
        frete = 150.0
        vnf = round(total_prod + ipi + frete, 2)

        if duplicatas:
            y -= 14
            c.setFont("Helvetica-Bold", 6.5)
            c.drawString(m, y + 4, "FATURA / DUPLICATA")
            y -= 26
            parcela = round(vnf / duplicatas, 2)
            wd = (W - 2 * m) / 4
            for k in range(duplicatas):
                valor = parcela if k < duplicatas - 1 else round(vnf - parcela * (duplicatas - 1), 2)
                x = m + k * wd
                c.rect(x, y, wd, 26)
                c.setFont("Helvetica", 6.5)
                c.drawString(x + 3, y + 16, f"{k + 1:03d}   {10 + k:02d}/12/2026   {_brl(valor)}")

        y -= 14
        c.setFont("Helvetica-Bold", 6.5)
        c.drawString(m, y + 4, "CÁLCULO DO IMPOSTO")
        y -= 22
        w5 = (W - 2 * m) / 5
        for i, (rot, val) in enumerate([
            ("BASE DE CÁLC. DO ICMS", total_prod), ("VALOR DO ICMS", icms), ("BASE DE CÁLC. ICMS S.T.", 0),
            ("VALOR DO ICMS SUBST.", 0), ("VALOR TOTAL DOS PRODUTOS", total_prod),
        ]):
            caixa(m + i * w5, y, w5, 22, rot, _brl(val), "dir")
        y -= 22
        w6 = (W - 2 * m) / 6
        for i, (rot, val) in enumerate([
            ("VALOR DO FRETE", frete), ("VALOR DO SEGURO", 0), ("DESCONTO", 0),
            ("OUTRAS DESPESAS", 0), ("VALOR TOTAL DO IPI", ipi), ("VALOR TOTAL DA NOTA", vnf),
        ]):
            caixa(m + i * w6, y, w6, 22, rot, _brl(val), "dir")

        y -= 14
        c.setFont("Helvetica-Bold", 6.5)
        c.drawString(m, y + 4, "DADOS DOS PRODUTOS / SERVIÇOS")
        cols = [("CÓDIGO", 50), ("DESCRIÇÃO DO PRODUTO / SERVIÇO", 165), ("NCM/SH", 42), ("CST", 22), ("CFOP", 26),
                ("UNID", 24), ("QUANT", 40), ("VALOR UNIT", 46), ("VALOR TOTAL", 52), ("B.CÁLC ICMS", 46),
                ("VALOR ICMS", 38)]
        larg_total = sum(w for _, w in cols)
        esc = (W - 2 * m) / larg_total
        cols = [(n, w * esc) for n, w in cols]
        y_cab = y - 14
        alt_corpo = 16 * len(itens) + 20
        x = m
        for nome, w in cols:
            c.rect(x, y_cab - alt_corpo, w, 14 + alt_corpo)
            c.setFont("Helvetica", 5.2)
            c.drawString(x + 2, y_cab + 4, nome)
            x += w
        c.line(m, y_cab, W - m, y_cab)
        yl = y_cab - 11
        for cod, desc, ncm, cfop, un, q, vu in itens:
            vp = round(q * vu, 2)
            vals = [cod, desc, ncm, "000", cfop, un, _brl(q), _brl(vu), _brl(vp), _brl(vp), _brl(round(vp * .18, 2))]
            x = m
            for (nome, w), v in zip(cols, vals):
                c.setFont("Helvetica", 6.5)
                if nome in {"QUANT", "VALOR UNIT", "VALOR TOTAL", "B.CÁLC ICMS", "VALOR ICMS"}:
                    c.drawRightString(x + w - 2, yl, v)
                else:
                    c.drawString(x + 2, yl, v)
                x += w
            yl -= 16
        y = y_cab - alt_corpo - 14
        c.setFont("Helvetica-Bold", 6.5)
        c.drawString(m, y + 4, "DADOS ADICIONAIS")
        c.rect(m, y - 50, W - 2 * m, 50)
        c.setFont("Helvetica", 5.5)
        c.drawString(m + 2, y - 7, "INFORMAÇÕES COMPLEMENTARES")
        c.setFont("Helvetica", 7)
        c.drawString(m + 2, y - 18, f"PEDIDO DE COMPRA 4500{numero}  ENTREGA NA OBRA 12")
        c.showPage()
        if boleto:
            c.setFont("Helvetica-Bold", 14)
            c.drawString(m, H - 60, "BANCO EXEMPLO S.A.   |001-9|   00190.00009 01234.567891 23456.789012 1 99990000012345")
            c.setFont("Helvetica", 10)
            c.drawString(m, H - 90, "LOCAL DE PAGAMENTO: PAGÁVEL PREFERENCIALMENTE EM QUALQUER BANCO ATÉ O VENCIMENTO")
            c.drawString(m, H - 110, "BENEFICIÁRIO: CASA DE MATERIAIS EXEMPLO LTDA   VENCIMENTO 10/12/2026   VALOR R$ 999,00")
            c.drawString(m, H - 140, "FICHA DE COMPENSAÇÃO   AUTENTICAÇÃO MECÂNICA")
            c.showPage()
    c.save()
    return chaves[0], buf.getvalue()


def escanear(pdf: bytes, dpi: int = 200, girar: int = 0) -> bytes:
    """Simula um scan: cada página vira só imagem (sem texto), opcionalmente de cabeça para baixo."""
    import io

    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf)
    imagens = [doc[i].render(scale=dpi / 72, grayscale=True).to_pil().convert("L") for i in range(len(doc))]
    doc.close()
    if girar:
        imagens = [im.rotate(girar, expand=True) for im in imagens]
    buf = io.BytesIO()
    imagens[0].save(buf, format="PDF", save_all=True, append_images=imagens[1:], resolution=dpi)
    return buf.getvalue()


def main(destino: str = "tests/amostras") -> None:
    pasta = Path(destino)
    pasta.mkdir(parents=True, exist_ok=True)
    _, xml1 = gerar_xml(numero=1)
    (pasta / "NFe_0001_casa_materiais.xml").write_bytes(xml1)
    _, xml3 = gerar_xml(numero=3, cnpj="11444777000161", emitente="FERRAGENS E TINTAS MODELO EIRELI",
                        itens=[("TIN-18", "TINTA ACRILICA BRANCA 18L", "32091010", "5102", "GL", 4, 289.90),
                               ("ROL-23", "ROLO DE LA 23CM", "96034090", "5102", "UN", 10, 18.50)],
                        data="2026-11-18")
    (pasta / "NFe_0003_ferragens.xml").write_bytes(xml3)
    _, pdf2 = gerar_danfe_pdf(numero=2)
    (pasta / "DANFE_0002_casa_materiais.pdf").write_bytes(pdf2)
    print(f"Amostras geradas em {pasta.resolve()}")


if __name__ == "__main__":
    main(*sys.argv[1:])
