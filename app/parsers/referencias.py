"""Nº de pedido e de contrato da empresa citados na nota.

Ideia do projeto ``Projeto_Automacao_PDFs``: os números internos (pedido e contrato do
sistema de compras) têm 10 dígitos e começam com prefixos conhecidos. O fornecedor costuma
escrevê-los nas informações complementares ou na descrição do item, nem sempre no campo
próprio da NF-e. Os prefixos são configuráveis em PREFIXOS_PEDIDO e PREFIXOS_CONTRATO.
"""
from __future__ import annotations

import os
import re


def _prefixos(var: str, padrao: str) -> list[str]:
    return [p.strip() for p in os.environ.get(var, padrao).split(",") if p.strip().isdigit()]


def _regex(prefixos: list[str]) -> re.Pattern | None:
    if not prefixos:
        return None
    alternativas = "|".join(f"{p}\\d{{{10 - len(p)}}}" for p in prefixos if len(p) < 10)
    return re.compile(rf"(?<!\d)({alternativas})(?!\d)") if alternativas else None


RE_PEDIDO = _regex(_prefixos("PREFIXOS_PEDIDO", "42000,43000,45000"))
RE_CONTRATO = _regex(_prefixos("PREFIXOS_CONTRATO", "47000,48000"))


def _textos(dados: dict) -> list[str]:
    textos = [dados.get("pedido_compra") or "", dados.get("contrato") or "", dados.get("info_complementar") or ""]
    for it in dados.get("itens") or []:
        textos += [str(it.get("pedido") or ""), it.get("descricao") or "", it.get("info_adicional") or ""]
    return textos


def _achar(rx: re.Pattern | None, textos: list[str]) -> str:
    if rx is None:
        return ""
    achados = list(dict.fromkeys(m.group(1) for t in textos for m in rx.finditer(t)))
    return " / ".join(achados)


def completar_pedido_e_contrato(dados: dict) -> None:
    """Preenche ``pedido_compra`` e ``contrato`` quando a nota não traz no campo próprio."""
    textos = _textos(dados)
    if not dados.get("pedido_compra"):
        dados["pedido_compra"] = _achar(RE_PEDIDO, textos)
    if not dados.get("contrato"):
        dados["contrato"] = _achar(RE_CONTRATO, textos)
