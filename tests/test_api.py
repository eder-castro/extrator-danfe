import io
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import func, select

from app import processing
from app.db import Nota, SessionLocal
from app.main import app
from tests.gerar_amostras import gerar_danfe_pdf, gerar_xml


def _logar(client: TestClient, nome: str) -> str:
    r = client.post("/auth/dev", data={"nome": nome, "email": f"{nome.lower()}@empresa.com"}, follow_redirects=False)
    assert r.status_code == 303
    return client.get("/api/me").json()["csrf"]


@pytest.fixture(scope="module")
def servidor():
    with TestClient(app) as c:  # inicia os workers (lifespan)
        yield c


def _cliente(nome: str):
    c = TestClient(app)
    csrf = _logar(c, nome)
    c.headers["X-CSRF-Token"] = csrf
    return c


def _novo_lote(c) -> int:
    r = c.post("/api/lotes", json={"nome": "teste"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _enviar(c, lote, arquivos: list[tuple[str, bytes]]):
    files = [("arquivos", (n, io.BytesIO(b))) for n, b in arquivos]
    r = c.post(f"/api/lotes/{lote}/arquivos", files=files)
    assert r.status_code == 200, r.text
    return r.json()


def _aguardar(c, lote, timeout=30):
    fim = time.time() + timeout
    while time.time() < fim:
        d = c.get(f"/api/lotes/{lote}").json()
        if not any(a["status"] in ("pendente", "processando") for a in d["arquivos"]):
            return d
        time.sleep(0.1)
    raise AssertionError("tempo esgotado")


def test_exige_login(servidor):
    c = TestClient(app)
    assert c.get("/api/lotes").status_code == 401
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "Entrar" in c.get("/login").text


def test_csrf_obrigatorio(servidor):
    c = TestClient(app)
    _logar(c, "Sem Token")
    assert c.post("/api/lotes", json={}).status_code == 403


def test_fluxo_completo_xml_pdf_zip(servidor):
    c = _cliente("Ana")
    lote = _novo_lote(c)
    _, xml = gerar_xml(numero=100)
    _, pdf = gerar_danfe_pdf(numero=101)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.writestr("pasta/NFe102.xml", gerar_xml(numero=102)[1])
        z.writestr("pasta/leiame.txt", "x")
    res = _enviar(c, lote, [
        ("NFe100.xml", xml), ("DANFE101.pdf", pdf), ("notas.zip", zbuf.getvalue()),
        ("planilha.docx", b"x"), ("quebrado.xml", b"<nfe"),
    ])
    assert len(res["aceitos"]) == 4  # 2 + 1 do zip + quebrado
    assert {r["nome"] for r in res["recusados"]} == {"notas.zip/pasta/leiame.txt", "planilha.docx"}

    d = _aguardar(c, lote)
    status = {a["nome"]: a["status"] for a in d["arquivos"]}
    assert status == {
        "NFe100.xml": "ok", "DANFE101.pdf": "ok", "notas.zip/pasta/NFe102.xml": "ok", "quebrado.xml": "erro",
    }

    r = c.get(f"/api/lotes/{lote}/excel")
    assert r.status_code == 200
    wb = load_workbook(io.BytesIO(r.content))
    numeros = sorted(wb["Notas"].cell(row=i, column=2).value for i in range(2, 5))
    assert numeros == [100, 101, 102]
    assert wb["Itens"].max_row == 1 + 9
    assert wb["Ocorrências"].max_row == 1 + 4

    # histórico e exportação por período
    assert any(l["id"] == lote for l in c.get("/api/lotes").json())
    r = c.get("/api/exportar", params={"inicio": "2026-11-01", "fim": "2026-11-30"})
    assert r.status_code == 200


def test_outro_usuario_nao_ve_lote(servidor):
    ana = _cliente("Ana2")
    lote = _novo_lote(ana)
    bruno = _cliente("Bruno2")
    assert bruno.get(f"/api/lotes/{lote}").status_code == 404
    assert bruno.get(f"/api/lotes/{lote}/excel").status_code == 404


def test_duplicada_mesmo_envio_simultaneo(servidor):
    """Dois usuários enviam a MESMA nota ao mesmo tempo: só uma é gravada."""
    _, xml = gerar_xml(numero=200)
    usuarios = [_cliente(f"Concorrente{i}") for i in range(6)]
    lotes = [_novo_lote(u) for u in usuarios]
    barreira = threading.Barrier(len(usuarios))

    def enviar(i):
        barreira.wait()
        _enviar(usuarios[i], lotes[i], [(f"copia{i}.xml", xml)])

    ts = [threading.Thread(target=enviar, args=(i,)) for i in range(len(usuarios))]
    [t.start() for t in ts]
    [t.join() for t in ts]

    resultados = [_aguardar(u, l)["arquivos"][0]["status"] for u, l in zip(usuarios, lotes)]
    assert sorted(resultados).count("ok") == 1
    assert resultados.count("duplicada") == len(usuarios) - 1
    with SessionLocal() as s:
        chave = gerar_xml(numero=200)[0]
        assert s.scalar(select(func.count()).select_from(Nota).where(Nota.chave == chave)) == 1


def test_xml_substitui_pdf(servidor):
    c = _cliente("Carla")
    lote = _novo_lote(c)
    chave, pdf = gerar_danfe_pdf(numero=300)
    _enviar(c, lote, [("DANFE300.pdf", pdf)])
    _aguardar(c, lote)
    with SessionLocal() as s:
        n = s.scalar(select(Nota).where(Nota.chave == chave))
        assert n.origem == "PDF" and n.versao == 1

    lote2 = _novo_lote(c)
    _enviar(c, lote2, [("NFe300.xml", gerar_xml(numero=300)[1])])
    d = _aguardar(c, lote2)
    assert d["arquivos"][0]["status"] == "atualizada"
    with SessionLocal() as s:
        n = s.scalar(select(Nota).where(Nota.chave == chave))
        assert n.origem == "XML" and n.versao == 2  # optimistic lock incrementou a versão

    # PDF depois do XML não rebaixa os dados
    lote3 = _novo_lote(c)
    _enviar(c, lote3, [("DANFE300-de-novo.pdf", pdf)])
    assert _aguardar(c, lote3)["arquivos"][0]["status"] == "duplicada"


def test_limite_de_pendencias(servidor, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "max_pendentes_por_usuario", 2)
    c = _cliente("Davi")
    lote = _novo_lote(c)
    files = [("arquivos", (f"n{i}.xml", io.BytesIO(b"<x/>"))) for i in range(3)]
    r = c.post(f"/api/lotes/{lote}/arquivos", files=files)
    assert r.status_code == 429
    assert "aguardando" in r.json()["detail"]


def test_fila_justa_alterna_usuarios():
    fila = processing._FilaJusta()
    for i in range(5):
        fila.colocar(1, 100 + i)  # usuário 1 manda muitos
    fila.colocar(2, 200)          # usuário 2 manda 1 depois
    fila.colocar(3, 300)
    ordem = [fila.pegar() for _ in range(7)]
    assert ordem[:3] == [100, 200, 300]  # o 2 e o 3 não esperam os 5 do usuário 1
    assert ordem[3:] == [101, 102, 103, 104]


def test_muitos_arquivos_em_paralelo(servidor):
    c = _cliente("Eva")
    lote = _novo_lote(c)
    arquivos = [(f"NFe{n}.xml", gerar_xml(numero=n)[1]) for n in range(1000, 1060)]
    for i in range(0, len(arquivos), 20):
        _enviar(c, lote, arquivos[i : i + 20])
    d = _aguardar(c, lote, timeout=60)
    assert sum(a["status"] == "ok" for a in d["arquivos"]) == 60


def test_consulta_incremental(servidor):
    c = _cliente("Fabio")
    lote = _novo_lote(c)
    _enviar(c, lote, [("NFe400.xml", gerar_xml(numero=400)[1])])
    _aguardar(c, lote)
    primeira = c.get(f"/api/lotes/{lote}").json()
    r = c.get(f"/api/lotes/{lote}", params={"alterados_desde": primeira["servidor_agora"], "apos_id": primeira["arquivos"][-1]["id"]})
    assert r.json()["arquivos"] == []  # nada mudou desde a última consulta
