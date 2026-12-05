import io
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select

from app import auth, onedrive, planilha, sincronizacao
from app.config import settings
from app.db import ArquivoRemoto, SessionLocal, apagar_config, gravar_config, ler_config
from app.main import app
from tests.fake_onedrive import FakeOneDrive
from tests.gerar_amostras import gerar_danfe_pdf, gerar_xml
from tests.test_api import _aguardar, _cliente, _enviar, _novo_lote

GraphReal = onedrive.Graph


@pytest.fixture(scope="module")
def servidor():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def fake(monkeypatch, servidor):
    f = FakeOneDrive()
    monkeypatch.setattr(onedrive, "Graph", lambda token_provider=None, transport=None: GraphReal(lambda: "tok", f.transport()))
    monkeypatch.setattr(onedrive, "_dormir", lambda s: None)
    gravar_config(onedrive_token="simulado", onedrive_conta="lotus@outlook.com")
    planilha._suja.clear()
    yield f
    apagar_config("onedrive_token", "onedrive_conta", "planilha_status", "planilha_msg", "sync_ultima")
    planilha._suja.clear()
    planilha._proxima_tentativa = 0


def _sync(c):
    r = c.post("/api/onedrive/sincronizar")
    assert r.status_code == 200, r.text
    return r.json()


def test_leitura_completa_e_planilha(fake):
    for n in (700, 701):
        fake.adicionar(f"NFe{n}.xml", gerar_xml(numero=n)[1])
    fake.adicionar("DANFE702.pdf", gerar_danfe_pdf(numero=702)[1])
    sub = fake.subpasta("Novembro")
    fake.adicionar("NFe703.xml", gerar_xml(numero=703)[1], pasta=sub)
    fake.adicionar("leia-me.txt", b"x")

    c = _cliente("Lia")
    d = _sync(c)
    assert d["novos"] == 4 and d["total_na_pasta"] == 4
    lote = _aguardar(c, d["lote_id"])
    assert sorted(a["nome"] for a in lote["arquivos"]) == ["DANFE702.pdf", "NFe700.xml", "NFe701.xml", "Novembro/NFe703.xml"]
    assert {a["status"] for a in lote["arquivos"]} == {"ok"}

    # a planilha é atualizada pela thread de fundo; aqui rodamos um ciclo na mão
    assert planilha.esta_suja()
    planilha._ciclo()
    arq = fake.caminho("Planilha de Notas.xlsx")
    assert arq is not None
    wb = load_workbook(io.BytesIO(arq["conteudo"]))
    numeros = {wb["Notas"].cell(row=i, column=2).value for i in range(2, wb["Notas"].max_row + 1)}
    assert {700, 701, 702, 703} <= numeros
    assert "Leia-me" in wb.sheetnames
    st = c.get("/api/onedrive/status").json()
    assert st["planilha_status"] == "ok" and st["planilha_url"].startswith("https://onedrive.live.com")

    # 2ª leitura: nada novo
    assert _sync(c)["novos"] == 0


def test_arquivo_alterado_e_lido_de_novo(fake):
    iid = fake.adicionar("DANFE710.pdf", gerar_danfe_pdf(numero=710)[1])
    c = _cliente("Rui")
    _aguardar(c, _sync(c)["lote_id"])
    fake.alterar(iid, gerar_xml(numero=710)[1])  # trocaram o PDF pelo XML com o mesmo nome
    d = _sync(c)
    assert d["novos"] == 1
    lote = _aguardar(c, d["lote_id"])
    assert lote["arquivos"][0]["status"] == "atualizada"


def test_falha_no_download_tenta_de_novo_na_proxima(fake):
    iid = fake.adicionar("NFe720.xml", gerar_xml(numero=720)[1])
    fake.itens[(fake.d2, iid)]["conteudo"] = None  # download vai dar 404
    c = _cliente("Gil")
    lote = _aguardar(c, _sync(c)["lote_id"])
    assert lote["arquivos"][0]["status"] == "erro"
    assert "próxima leitura" in lote["arquivos"][0]["mensagem"]
    fake.itens[(fake.d2, iid)]["conteudo"] = gerar_xml(numero=720)[1]
    d = _sync(c)
    assert d["novos"] == 1
    assert _aguardar(c, d["lote_id"])["arquivos"][0]["status"] == "ok"


def test_so_uma_leitura_por_vez(fake, monkeypatch):
    original = sincronizacao._sincronizar
    liberar = threading.Event()

    def lento(uid):
        liberar.wait(10)  # segura a 1ª leitura até a 2ª ter sido recusada
        return original(uid)

    monkeypatch.setattr(sincronizacao, "_sincronizar", lento)
    a, b = _cliente("Paralelo1"), _cliente("Paralelo2")
    resultado = {}
    t = threading.Thread(target=lambda: resultado.setdefault("a", a.post("/api/onedrive/sincronizar").status_code))
    t.start()
    for _ in range(1000):
        if sincronizacao._trava.locked():
            break
        time.sleep(0.01)
    assert sincronizacao._trava.locked()
    r = b.post("/api/onedrive/sincronizar")
    assert r.status_code == 409 and "Paralelo1" in r.json()["detail"]
    liberar.set()
    t.join()
    assert resultado["a"] == 200


def test_planilha_aberta_tenta_depois(fake):
    fake.adicionar("NFe730.xml", gerar_xml(numero=730)[1])
    c = _cliente("Ivo")
    _aguardar(c, _sync(c)["lote_id"])
    planilha._ciclo()
    arq = fake.caminho("Planilha de Notas.xlsx")
    fake.bloqueados.add(arq["id"])

    planilha.marcar_suja()
    planilha._ciclo()
    assert ler_config("planilha_status") == "em_uso"
    assert planilha.esta_suja()  # continua pendente para a próxima tentativa

    fake.bloqueados.clear()
    planilha._proxima_tentativa = 0
    planilha._ciclo()
    assert ler_config("planilha_status") == "ok" and not planilha.esta_suja()


def test_coluna_do_usuario_sobrevive_a_atualizacao(fake):
    fake.adicionar("NFe750.xml", gerar_xml(numero=750)[1])
    c = _cliente("Bia")
    _aguardar(c, _sync(c)["lote_id"])
    planilha._ciclo()
    arq = fake.caminho("Planilha de Notas.xlsx")

    # alguém abre a planilha no Excel e acrescenta "Pago em" na nota 750
    wb = load_workbook(io.BytesIO(arq["conteudo"]))
    ws = wb["Notas"]
    col = ws.max_column + 1
    ws.cell(row=1, column=col, value="Pago em")
    linha = next(r for r in range(2, ws.max_row + 1) if ws.cell(row=r, column=2).value == 750)
    ws.cell(row=linha, column=col, value="pago dia 10")
    buf = io.BytesIO()
    wb.save(buf)
    arq["conteudo"] = buf.getvalue()

    fake.adicionar("NFe751.xml", gerar_xml(numero=751)[1])
    _aguardar(c, _sync(c)["lote_id"])
    planilha._ciclo()
    ws = load_workbook(io.BytesIO(fake.caminho("Planilha de Notas.xlsx")["conteudo"]))["Notas"]
    cab = [x.value for x in ws[1]]
    assert "Pago em" in cab
    linhas = {ws.cell(row=r, column=2).value: r for r in range(2, ws.max_row + 1)}
    assert 751 in linhas
    assert ws.cell(row=linhas[750], column=cab.index("Pago em") + 1).value == "pago dia 10"
    assert ws.cell(row=linhas[750], column=cab.index("Arquivo(s) de origem") + 1).value == "NFe750.xml"


def test_nota_arrastada_e_copiada_para_onedrive(fake):
    c = _cliente("Edu")
    lote = _novo_lote(c)
    _enviar(c, lote, [("minha-nota.xml", gerar_xml(numero=740)[1])])
    _aguardar(c, lote)
    copia = fake.caminho("Notas", "Enviadas pelo app", "2026-11", "minha-nota.xml")
    assert copia is not None
    assert _sync(c)["novos"] == 0  # a cópia não é processada de novo


def test_pasta_inexistente(fake, monkeypatch):
    monkeypatch.setattr(settings, "onedrive_pasta_notas", "Rede Lotus/Nao Existe")
    r = _cliente("Ana3").post("/api/onedrive/sincronizar")
    assert r.status_code == 502
    assert "Nao Existe" in r.json()["detail"] and "Adicionar a Meus arquivos" in r.json()["detail"]


def test_envio_grande_em_blocos_e_espera_429(fake):
    fake.falhar_429 = 2
    g = onedrive.Graph()
    conteudo = bytes(range(256)) * 40000  # ~10 MB -> sessão de upload em 2 blocos
    g.enviar_no_caminho("Rede Lotus/grande.bin", conteudo)
    assert fake.caminho("grande.bin")["conteudo"] == conteudo
    assert any(r.endswith("createUploadSession") for r in fake.requisicoes)


def test_sem_conexao(servidor):
    apagar_config("onedrive_token")
    r = _cliente("Zeca").post("/api/onedrive/sincronizar")
    assert r.status_code == 409 and "administrador" in r.json()["detail"]


def test_somente_admin_conecta(servidor, monkeypatch):
    monkeypatch.setattr(settings, "azure_client_id", "x")
    monkeypatch.setattr(settings, "azure_client_secret", "y")
    comum = _cliente("Comum")
    assert comum.get("/onedrive/conectar", follow_redirects=False).status_code == 403
    assert comum.post("/api/onedrive/desconectar").status_code == 403
    admin = TestClient(app)
    admin.post("/auth/dev", data={"nome": "Admin", "email": "admin@empresa.com"})
    admin.headers["X-CSRF-Token"] = admin.get("/api/me").json()["csrf"]
    assert admin.get("/api/me").json()["admin"] is True
    assert admin.post("/api/onedrive/desconectar").status_code == 200


# ------------------------------------------------------------------ login Google
@pytest.fixture
def google(monkeypatch, servidor):
    monkeypatch.setattr(settings, "google_client_id", "cliente-google")
    monkeypatch.setattr(settings, "google_client_secret", "segredo")
    monkeypatch.setattr(settings, "allowed_emails", ["liberado@gmail.com"])
    monkeypatch.setattr(auth, "trocar_codigo_google", lambda code, verifier: {"id_token": "tok"})


def _login_google(monkeypatch, email, nonce_certo=True, verificado=True):
    c = TestClient(app)
    r = c.get("/auth/google", follow_redirects=False)
    assert r.status_code == 303
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["scope"] == ["openid email profile"]
    claims = {"sub": f"sub-{email}", "email": email, "email_verified": verificado, "name": "Fulana",
              "nonce": q["nonce"][0] if nonce_certo else "outro"}
    monkeypatch.setattr(auth, "validar_id_token_google", lambda t: claims)
    r = c.get("/auth/google/callback", params={"code": "abc", "state": q["state"][0]}, follow_redirects=False)
    return c, r


def test_google_login_liberado(google, monkeypatch):
    c, r = _login_google(monkeypatch, "liberado@gmail.com")
    assert r.headers["location"] == "/"
    assert c.get("/api/me").json()["email"] == "liberado@gmail.com"


def test_google_login_nao_liberado(google, monkeypatch):
    c, r = _login_google(monkeypatch, "estranho@gmail.com")
    assert r.headers["location"].startswith("/login?erro=")
    assert c.get("/api/me").status_code == 401


def test_google_nonce_errado_ou_email_nao_verificado(google, monkeypatch):
    _, r = _login_google(monkeypatch, "liberado@gmail.com", nonce_certo=False)
    assert r.headers["location"].startswith("/login?erro=")
    _, r = _login_google(monkeypatch, "liberado@gmail.com", verificado=False)
    assert r.headers["location"].startswith("/login?erro=")


def test_google_state_forjado(google):
    c = TestClient(app)
    c.get("/auth/google", follow_redirects=False)
    r = c.get("/auth/google/callback", params={"code": "abc", "state": "forjado"}, follow_redirects=False)
    assert r.headers["location"].startswith("/login?erro=")


def test_acesso_removido_derruba_sessao(google, monkeypatch):
    c, _ = _login_google(monkeypatch, "liberado@gmail.com")
    assert c.get("/api/me").status_code == 200
    monkeypatch.setattr(settings, "allowed_emails", [])
    assert c.get("/api/me").status_code == 401
