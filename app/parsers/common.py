"""Utilidades compartilhadas pelos leitores de XML e PDF."""
from __future__ import annotations

import re

UF_POR_CODIGO = {
    "11": "RO", "12": "AC", "13": "AM", "14": "RR", "15": "PA", "16": "AP", "17": "TO",
    "21": "MA", "22": "PI", "23": "CE", "24": "RN", "25": "PB", "26": "PE", "27": "AL",
    "28": "SE", "29": "BA", "31": "MG", "32": "ES", "33": "RJ", "35": "SP", "41": "PR",
    "42": "SC", "43": "RS", "50": "MS", "51": "MT", "52": "GO", "53": "DF",
}

MODALIDADE_FRETE = {
    "0": "Emitente (CIF)",
    "1": "Destinatário (FOB)",
    "2": "Terceiros",
    "3": "Próprio - remetente",
    "4": "Próprio - destinatário",
    "9": "Sem frete",
}


class ErroLeitura(Exception):
    """Erro com mensagem amigável para o usuário final."""


class NaoEhNota(ErroLeitura):
    """Arquivo válido, mas que não é uma NF-e (ex.: evento, CT-e, boleto)."""


def so_digitos(texto: str | None) -> str:
    return re.sub(r"\D", "", texto or "")


def chave_valida(chave: str) -> bool:
    """Valida o dígito verificador (módulo 11) da chave de acesso de 44 dígitos."""
    if len(chave) != 44 or not chave.isdigit():
        return False
    pesos = [2, 3, 4, 5, 6, 7, 8, 9]
    soma = sum(int(d) * pesos[i % 8] for i, d in enumerate(reversed(chave[:43])))
    resto = soma % 11
    dv = 0 if resto < 2 else 11 - resto
    return dv == int(chave[43])


def cnpj_valido(cnpj: str) -> bool:
    """Confere os dois dígitos verificadores do CNPJ (evita aceitar lixo de OCR)."""
    if not re.fullmatch(r"\d{14}", cnpj or "") or cnpj == cnpj[0] * 14:
        return False

    def dv(base: str) -> str:
        pesos = list(range(len(base) - 7, 1, -1)) + list(range(9, 1, -1))
        resto = sum(int(d) * p for d, p in zip(base, pesos)) % 11
        return "0" if resto < 2 else str(11 - resto)

    return dv(cnpj[:12]) == cnpj[12] and dv(cnpj[:13]) == cnpj[13]


# Nota sem chave legível (DANFE escaneada ruim): identificada por emitente + série + número.
PREFIXO_PROVISORIA = "PROV"


def chave_provisoria(cnpj: str, serie: str, numero: str) -> str:
    return f"{PREFIXO_PROVISORIA}{cnpj}{int(serie or 0):03d}{int(numero):09d}"


def chave_provisoria_de(chave: str) -> str:
    """A chave provisória que uma nota com esta chave real teria recebido."""
    return f"{PREFIXO_PROVISORIA}{chave[6:20]}{chave[22:25]}{chave[25:34]}"


def eh_provisoria(chave: str | None) -> bool:
    return bool(chave) and chave.startswith(PREFIXO_PROVISORIA)


def decompor_chave(chave: str) -> dict:
    """Extrai as informações embutidas na chave de acesso."""
    return {
        "uf": UF_POR_CODIGO.get(chave[0:2], chave[0:2]),
        "ano_mes": f"20{chave[2:4]}-{chave[4:6]}",
        "emitente_cnpj": chave[6:20],
        "modelo": chave[20:22],
        "serie": str(int(chave[22:25])),
        "numero": str(int(chave[25:34])),
    }


def formatar_cnpj_cpf(doc: str) -> str:
    d = so_digitos(doc)
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    if len(d) == 11:
        return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"
    return doc or ""


def numero_br(texto: str | None) -> float | None:
    """Converte '1.234,56' (ou '1234.56') em float."""
    if texto is None:
        return None
    t = str(texto).strip().replace("R$", "").replace(" ", "")
    if not t:
        return None
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None
