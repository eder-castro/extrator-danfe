"""OCR de DANFE escaneada (PDF que é só imagem).

Ideia trazida do projeto ``automacao-danfe``, com uma diferença de arquitetura:
o OCR aqui devolve **palavras com coordenadas no mesmo formato do pdfplumber**
(``text, x0, x1, top, bottom`` em pontos). Assim, o mesmo leitor de layout de
``danfe_pdf`` serve para PDF digital e escaneado; só as tolerâncias mudam.

Cada página passa por:

1. renderização em 300 dpi (pypdfium2, que já vem com o pdfplumber);
2. correção de rotação (página de cabeça para baixo ou deitada), via OSD do Tesseract;
3. OCR com posição de cada palavra (``image_to_data``);
4. leitura do **código de barras CODE-128** da DANFE, que carrega a chave de acesso.
   Mesmo em scans ruins ele costuma decodificar, e a chave é validada pelo dígito
   verificador.

Tudo é opcional: sem Tesseract instalado, ``disponivel()`` retorna False e o
sistema volta a pedir o XML, como antes.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field

from .common import chave_valida, so_digitos

DPI = 300
PT_POR_PX = 72 / DPI
IDIOMA = "por"
MAX_PAGINAS = 30
# OCR é pesado (CPU e ~30 MB de memória por página): no máximo N PDFs escaneados por vez,
# para não travar a leitura dos XMLs e PDFs digitais que estão na fila.
_vagas = threading.BoundedSemaphore(max(1, int(os.environ.get("OCR_SIMULTANEOS", "2"))))


@dataclass
class PaginaOCR:
    palavras: list[dict]
    texto: str
    chave_barras: str = ""
    girada: int = 0
    avisos: list[str] = field(default_factory=list)


def disponivel() -> bool:
    if os.environ.get("OCR_ATIVO", "true").strip().lower() in ("0", "false", "nao", "não", "no"):
        return False
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    return shutil.which("tesseract") is not None


def _endireitar(img):
    """Gira a página se o Tesseract detectar que ela está de lado ou invertida."""
    import pytesseract

    try:
        pequena = img.resize((img.width // 2, img.height // 2))
        osd = pytesseract.image_to_osd(pequena, output_type=pytesseract.Output.DICT)
        rotacao = int(osd.get("rotate", 0)) % 360
        if rotacao and float(osd.get("orientation_conf", 0)) >= 2:
            # "rotate" é o quanto girar no sentido horário; PIL gira no anti-horário
            return img.rotate(-rotacao, expand=True), rotacao
    except Exception:  # noqa: BLE001 - página com pouco texto: OSD não decide
        pass
    return img, 0


def _palavras(img, psm: int = 3) -> tuple[list[dict], str]:
    import pytesseract

    d = pytesseract.image_to_data(img, lang=IDIOMA, output_type=pytesseract.Output.DICT, config=f"--psm {psm}")
    palavras: list[dict] = []
    linhas: dict[tuple, list[str]] = {}
    for i, txt in enumerate(d["text"]):
        txt = (txt or "").strip()
        try:
            conf = float(d["conf"][i])
        except (TypeError, ValueError):
            conf = -1
        if not txt or conf < 0:
            continue
        x, y, w, h = d["left"][i], d["top"][i], d["width"][i], d["height"][i]
        palavras.append({
            "text": txt,
            "x0": x * PT_POR_PX,
            "x1": (x + w) * PT_POR_PX,
            "top": y * PT_POR_PX,
            "bottom": (y + h) * PT_POR_PX,
            "conf": conf,
        })
        linhas.setdefault((d["block_num"][i], d["par_num"][i], d["line_num"][i]), []).append(txt)
    texto = "\n".join(" ".join(p) for p in linhas.values())
    return palavras, texto


def chave_por_codigo_de_barras(img) -> str:
    """Chave de acesso pelo CODE-128 da DANFE (boletos usam outro padrão, o I2/5)."""
    if not shutil.which("zbarimg"):
        return ""
    from PIL import ImageOps

    cinza = ImageOps.grayscale(img)
    variantes = [cinza] + [cinza.point(lambda v, t=t: 0 if v < t else 255) for t in (190, 150)]
    for im in variantes:
        with tempfile.NamedTemporaryFile(suffix=".png") as arq:
            im.save(arq.name)
            try:
                proc = subprocess.run(
                    ["zbarimg", "--quiet", "-Sdisable", "-Scode128.enable", arq.name],
                    capture_output=True, text=True, timeout=60,
                )
            except (subprocess.SubprocessError, OSError):
                return ""
        for linha in proc.stdout.splitlines():
            if linha.startswith("CODE-128:"):
                dig = so_digitos(linha.split(":", 1)[1])
                if chave_valida(dig):
                    return dig
    return ""


def ler_paginas(conteudo: bytes, psm: int = 3, anteriores: list[PaginaOCR] | None = None) -> list[PaginaOCR]:
    """OCR de todas as páginas.

    ``psm`` é o modo de segmentação do Tesseract: 3 (automático) acerta mais em scans
    reais; 6 (bloco único) lê melhor valores colados nas bordas das caixas. ``anteriores``
    reaproveita rotação e código de barras de uma leitura anterior do mesmo PDF.
    """
    with _vagas:
        return _ler_paginas(conteudo, psm, anteriores)


def _ler_paginas(conteudo: bytes, psm: int, anteriores: list[PaginaOCR] | None) -> list[PaginaOCR]:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(conteudo)
    try:
        paginas = []
        for i in range(min(len(pdf), MAX_PAGINAS)):
            img = pdf[i].render(scale=DPI / 72, grayscale=True).to_pil()
            ant = anteriores[i] if anteriores and i < len(anteriores) else None
            if ant is None:
                img, girada = _endireitar(img)
            else:
                girada = ant.girada
                if girada:
                    img = img.rotate(-girada, expand=True)
            palavras, texto = _palavras(img, psm)
            pag = PaginaOCR(palavras=palavras, texto=texto, girada=girada)
            pag.chave_barras = ant.chave_barras if ant else chave_por_codigo_de_barras(img)
            paginas.append(pag)
            del img
        return paginas
    finally:
        pdf.close()
