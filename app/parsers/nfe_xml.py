"""Leitura do XML da NF-e / NFC-e (layout 4.00, compatível com 3.10)."""
from __future__ import annotations

from datetime import datetime

from lxml import etree

from .common import MODALIDADE_FRETE, ErroLeitura, NaoEhNota, chave_valida, so_digitos

NS = "http://www.portalfiscal.inf.br/nfe"

# Parser seguro: sem entidades externas / rede (evita XXE)
_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, recover=False)


def _local(tag) -> str:
    return etree.QName(tag).localname if isinstance(tag, str) else ""


def _find(el, path: str):
    """Busca ignorando namespace. ``path`` usa '/' entre nomes locais."""
    if el is None:
        return None
    cur = el
    for part in path.split("/"):
        nxt = None
        for child in cur:
            if _local(child.tag) == part:
                nxt = child
                break
        if nxt is None:
            return None
        cur = nxt
    return cur


def _findall(el, name: str):
    if el is None:
        return []
    return [c for c in el if _local(c.tag) == name]


def _txt(el, path: str, default: str = "") -> str:
    node = _find(el, path)
    return node.text.strip() if node is not None and node.text else default


def _num(el, path: str) -> float | None:
    t = _txt(el, path)
    if not t:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _data(texto: str) -> str | None:
    if not texto:
        return None
    try:
        # 2024-03-15T10:20:30-03:00  ->  mantém data/hora local da emissão
        return datetime.fromisoformat(texto[:19]).isoformat()
    except ValueError:
        try:
            return datetime.strptime(texto[:10], "%Y-%m-%d").isoformat()
        except ValueError:
            return None


def _primeiro_grupo(el):
    """Retorna o primeiro filho (ex.: ICMS00, ICMS20, ICMSSN102...)."""
    if el is None:
        return None
    for c in el:
        if isinstance(c.tag, str):
            return c
    return None


def _ler_item(det) -> dict:
    prod = _find(det, "prod")
    imposto = _find(det, "imposto")
    icms = _primeiro_grupo(_find(imposto, "ICMS"))
    ipi = _find(imposto, "IPI")
    ipi_trib = _find(ipi, "IPITrib") if ipi is not None else None
    pis = _primeiro_grupo(_find(imposto, "PIS"))
    cofins = _primeiro_grupo(_find(imposto, "COFINS"))
    # rastreabilidade (medicamentos, alimentos...): um grupo <rastro> por lote
    rastros = _findall(prod, "rastro")

    def juntar(tag: str, data: bool = False) -> str:
        vals = [_txt(r, tag) for r in rastros]
        if data:
            vals = ["/".join(reversed(v[:10].split("-"))) if v else "" for v in vals]
        return " / ".join(dict.fromkeys(v for v in vals if v))

    return {
        "n_item": int(det.get("nItem", "0") or 0),
        "codigo": _txt(prod, "cProd"),
        "ean": _txt(prod, "cEAN") if _txt(prod, "cEAN") != "SEM GTIN" else "",
        "descricao": _txt(prod, "xProd"),
        "ncm": _txt(prod, "NCM"),
        "cest": _txt(prod, "CEST"),
        "cfop": _txt(prod, "CFOP"),
        "unidade": _txt(prod, "uCom"),
        "quantidade": _num(prod, "qCom"),
        "valor_unitario": _num(prod, "vUnCom"),
        "valor_total": _num(prod, "vProd"),
        "valor_desconto": _num(prod, "vDesc"),
        "valor_frete": _num(prod, "vFrete"),
        "valor_outros": _num(prod, "vOutro"),
        "pedido": _txt(prod, "xPed"),
        "item_pedido": _txt(prod, "nItemPed"),
        "icms_origem": _txt(icms, "orig"),
        "icms_cst": _txt(icms, "CST") or _txt(icms, "CSOSN"),
        "icms_base": _num(icms, "vBC"),
        "icms_aliquota": _num(icms, "pICMS"),
        "icms_valor": _num(icms, "vICMS"),
        "icms_st_valor": _num(icms, "vICMSST"),
        "ipi_cst": _txt(ipi_trib, "CST") or _txt(_primeiro_grupo(ipi) if ipi is not None else None, "CST"),
        "ipi_aliquota": _num(ipi_trib, "pIPI"),
        "ipi_valor": _num(ipi_trib, "vIPI"),
        "pis_aliquota": _num(pis, "pPIS"),
        "pis_valor": _num(pis, "vPIS"),
        "cofins_aliquota": _num(cofins, "pCOFINS"),
        "cofins_valor": _num(cofins, "vCOFINS"),
        "info_adicional": _txt(det, "infAdProd"),
        "lote": juntar("nLote"),
        "data_fabricacao": juntar("dFab", data=True),
        "data_validade": juntar("dVal", data=True),
    }


def ler_xml(conteudo: bytes) -> dict:
    try:
        root = etree.fromstring(conteudo, _PARSER)
    except etree.XMLSyntaxError as exc:
        raise ErroLeitura("O arquivo XML está corrompido ou incompleto.") from exc

    raiz = _local(root.tag)
    if raiz in {"procEventoNFe", "evento", "envEvento", "retEnvEvento"}:
        raise NaoEhNota("Este XML é um evento (cancelamento, carta de correção etc.), não uma nota fiscal.")
    if raiz in {"cteProc", "CTe"}:
        raise NaoEhNota("Este XML é um conhecimento de transporte (CT-e), não uma nota de materiais.")
    if raiz in {"mdfeProc", "MDFe", "CFe"}:
        raise NaoEhNota(f"Este XML não é uma NF-e de materiais (tipo: {raiz}).")
    # NFS-e (serviços): cada prefeitura tem seu formato. A de São Paulo também se chama
    # "NFe", mas tem ChaveNFe/DataEmissaoNFe em vez de infNFe.
    filhos = {_local(c.tag) for c in root if isinstance(c.tag, str)}
    if (
        "nfs" in raiz.lower()
        or raiz in {"RetornoConsulta", "CompNfse", "ConsultarNfseResposta", "xmlNfpse"}
        or (raiz.lower() == "nfe" and filhos & {"ChaveNFe", "NotaFiscal", "DataEmissaoNFe"})
    ):
        raise NaoEhNota(
            "Este XML é de uma nota de serviço (NFS-e). O sistema lê apenas notas de materiais (NF-e)."
        )

    if raiz == "nfeProc":
        nfe = _find(root, "NFe")
        prot = _find(root, "protNFe/infProt")
    elif raiz == "NFe":
        nfe, prot = root, None
    else:
        raise NaoEhNota("Este XML não é uma NF-e.")

    inf = _find(nfe, "infNFe")
    if inf is None:
        raise ErroLeitura("XML de NF-e sem o grupo de informações da nota (infNFe).")

    chave = so_digitos(inf.get("Id", ""))
    if not chave_valida(chave):
        chave_prot = so_digitos(_txt(prot, "chNFe"))
        if chave_valida(chave_prot):
            chave = chave_prot
        else:
            raise ErroLeitura("Não foi possível identificar uma chave de acesso válida no XML.")

    ide = _find(inf, "ide")
    emit = _find(inf, "emit")
    dest = _find(inf, "dest")
    tot = _find(inf, "total/ICMSTot")
    transp = _find(inf, "transp")
    transporta = _find(transp, "transporta")
    vol = _find(transp, "vol")
    cobr = _find(inf, "cobr")
    inf_adic = _find(inf, "infAdic")
    compra = _find(inf, "compra")

    avisos = []
    situacao = "Sem protocolo de autorização"
    protocolo = ""
    if prot is not None:
        c_stat = _txt(prot, "cStat")
        protocolo = _txt(prot, "nProt")
        situacao = f"{c_stat} - {_txt(prot, 'xMotivo')}".strip(" -")
        if c_stat not in {"100", "150"}:
            avisos.append(f"Nota não autorizada pela SEFAZ ({situacao}).")
    else:
        avisos.append("XML sem protocolo de autorização da SEFAZ (pode ser apenas o arquivo assinado).")

    ender_emit = _find(emit, "enderEmit")
    ender_dest = _find(dest, "enderDest")

    duplicatas = [
        {"numero": _txt(d, "nDup"), "vencimento": _txt(d, "dVenc"), "valor": _num(d, "vDup")}
        for d in _findall(cobr, "dup")
    ]

    itens = [_ler_item(det) for det in _findall(inf, "det")]

    return {
        "origem": "XML",
        "chave": chave,
        "numero": _txt(ide, "nNF"),
        "serie": _txt(ide, "serie"),
        "modelo": _txt(ide, "mod"),
        "data_emissao": _data(_txt(ide, "dhEmi") or _txt(ide, "dEmi")),
        "data_saida_entrada": _data(_txt(ide, "dhSaiEnt") or _txt(ide, "dSaiEnt")),
        "natureza_operacao": _txt(ide, "natOp"),
        "tipo_operacao": {"0": "Entrada", "1": "Saída"}.get(_txt(ide, "tpNF"), _txt(ide, "tpNF")),
        "emitente": {
            "cnpj_cpf": _txt(emit, "CNPJ") or _txt(emit, "CPF"),
            "nome": _txt(emit, "xNome"),
            "fantasia": _txt(emit, "xFant"),
            "ie": _txt(emit, "IE"),
            "endereco": ", ".join(
                p for p in [_txt(ender_emit, "xLgr"), _txt(ender_emit, "nro"), _txt(ender_emit, "xBairro")] if p
            ),
            "municipio": _txt(ender_emit, "xMun"),
            "uf": _txt(ender_emit, "UF"),
            "cep": _txt(ender_emit, "CEP"),
            "telefone": _txt(ender_emit, "fone"),
        },
        "destinatario": {
            "cnpj_cpf": _txt(dest, "CNPJ") or _txt(dest, "CPF") or _txt(dest, "idEstrangeiro"),
            "nome": _txt(dest, "xNome"),
            "ie": _txt(dest, "IE"),
            "municipio": _txt(ender_dest, "xMun"),
            "uf": _txt(ender_dest, "UF"),
            "email": _txt(dest, "email"),
        },
        "totais": {
            "base_icms": _num(tot, "vBC"),
            "valor_icms": _num(tot, "vICMS"),
            "base_icms_st": _num(tot, "vBCST"),
            "valor_icms_st": _num(tot, "vST"),
            "valor_produtos": _num(tot, "vProd"),
            "valor_frete": _num(tot, "vFrete"),
            "valor_seguro": _num(tot, "vSeg"),
            "valor_desconto": _num(tot, "vDesc"),
            "valor_ipi": _num(tot, "vIPI"),
            "valor_pis": _num(tot, "vPIS"),
            "valor_cofins": _num(tot, "vCOFINS"),
            "valor_outros": _num(tot, "vOutro"),
            "valor_total": _num(tot, "vNF"),
        },
        "transporte": {
            "modalidade_frete": MODALIDADE_FRETE.get(_txt(transp, "modFrete"), _txt(transp, "modFrete")),
            "transportadora_cnpj": _txt(transporta, "CNPJ") or _txt(transporta, "CPF"),
            "transportadora_nome": _txt(transporta, "xNome"),
            "volumes": _num(vol, "qVol"),
            "peso_liquido": _num(vol, "pesoL"),
            "peso_bruto": _num(vol, "pesoB"),
        },
        "pedido_compra": _txt(compra, "xPed"),
        "contrato": _txt(compra, "xCont"),
        "duplicatas": duplicatas,
        "protocolo": protocolo,
        "situacao": situacao,
        "info_complementar": _txt(inf_adic, "infCpl"),
        "itens": itens,
        "avisos": avisos,
    }
