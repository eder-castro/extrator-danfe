"""OneDrive simulado (imita a Microsoft Graph) para testes, via httpx.MockTransport."""
from __future__ import annotations

import itertools
import json
import re
import uuid
from urllib.parse import parse_qs

import httpx

_seq = itertools.count(1)


class FakeOneDrive:
    PAGINA = 3  # força paginação (@odata.nextLink)

    def __init__(self):
        u = uuid.uuid4().hex[:8]
        self.d1, self.d2 = f"D1-{u}", f"D2-{u}"  # D1: OneDrive de quem conectou; D2: dono da pasta compartilhada
        self.itens: dict[tuple[str, str], dict] = {}
        self.raiz = self._novo(self.d1, None, "root", pasta=True)
        self.lotus = self._novo(self.d2, None, "Rede Lotus", pasta=True)
        # Atalho "Rede Lotus" em Meus arquivos apontando para a pasta compartilhada
        self._novo(self.d1, self.raiz, "Rede Lotus", remoto=(self.d2, self.lotus))
        self.notas = self._novo(self.d2, self.lotus, "Notas", pasta=True)
        self.bloqueados: set[str] = set()
        self.falhar_429 = 0
        self.sessoes: dict[str, dict] = {}
        self.requisicoes: list[str] = []

    # ---------------------------------------------------------------- dados
    def _novo(self, drive, pai, nome, pasta=False, conteudo=None, remoto=None):
        iid = f"i{next(_seq)}"
        self.itens[(drive, iid)] = {
            "drive": drive, "id": iid, "pai": pai, "nome": nome, "pasta": pasta,
            "conteudo": conteudo, "remoto": remoto, "ctag": f"c{next(_seq)}",
        }
        return iid

    def adicionar(self, nome: str, conteudo: bytes, pasta: str | None = None) -> str:
        return self._novo(self.d2, pasta or self.notas, nome, conteudo=conteudo)

    def subpasta(self, nome: str, pai: str | None = None) -> str:
        return self._novo(self.d2, pai or self.notas, nome, pasta=True)

    def alterar(self, iid: str, conteudo: bytes) -> None:
        it = self.itens[(self.d2, iid)]
        it["conteudo"], it["ctag"] = conteudo, f"c{next(_seq)}"

    def achar(self, drive, pai, nome):
        for it in self.itens.values():
            if it["drive"] == drive and it["pai"] == pai and it["nome"].casefold() == nome.casefold():
                return it
        return None

    def caminho(self, *partes) -> dict | None:
        drive, atual = self.d2, self.lotus
        it = None
        for p in partes:
            it = self.achar(drive, atual, p)
            if it is None:
                return None
            atual = it["id"]
        return it

    def _json_item(self, it):
        j = {"id": it["id"], "name": it["nome"], "cTag": it["ctag"],
             "parentReference": {"driveId": it["drive"]},
             "webUrl": f"https://onedrive.live.com/edit?id={it['id']}"}
        if it["remoto"]:
            d, i = it["remoto"]
            j["remoteItem"] = {"id": i, "folder": {}, "parentReference": {"driveId": d}}
        elif it["pasta"]:
            j["folder"] = {}
        else:
            j["file"] = {}
            j["size"] = len(it["conteudo"] or b"")
        return j

    def _gravar(self, drive, pai, nome, conteudo, conflito):
        existente = self.achar(drive, pai, nome)
        if existente and conflito == "replace":
            if existente["id"] in self.bloqueados:
                return httpx.Response(423, json={"error": {"code": "resourceLocked"}})
            existente["conteudo"], existente["ctag"] = conteudo, f"c{next(_seq)}"
            return httpx.Response(200, json=self._json_item(existente))
        if existente and conflito == "rename":
            base, _, ext = nome.rpartition(".")
            nome = f"{base} 1.{ext}"
        iid = self._novo(drive, pai, nome, conteudo=conteudo)
        return httpx.Response(201, json=self._json_item(self.itens[(drive, iid)]))

    # ---------------------------------------------------------------- HTTP
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handler)

    def _handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.requisicoes.append(f"{req.method} {path}")
        if self.falhar_429 > 0:
            self.falhar_429 -= 1
            return httpx.Response(429, headers={"Retry-After": "0"})

        if req.url.host == "upload.fake":
            return self._bloco(req)
        if req.headers.get("authorization") != "Bearer tok":
            return httpx.Response(401)

        if path == "/v1.0/me/drive":
            return httpx.Response(200, json={"id": self.d1})
        if path == "/v1.0/me/drive/root":
            return httpx.Response(200, json={"id": self.raiz})

        m = re.fullmatch(r"/v1.0/drives/([^/]+)/items/([^/:]+):/(.+):/(content|createUploadSession)", path)
        if m:
            drive, pai, nome, acao = m.groups()
            q = parse_qs(req.url.query.decode())
            if acao == "content":
                return self._gravar(drive, pai, nome, req.content, q.get("@microsoft.graph.conflictBehavior", ["replace"])[0])
            conflito = json.loads(req.content)["item"]["@microsoft.graph.conflictBehavior"]
            sid = uuid.uuid4().hex
            self.sessoes[sid] = {"drive": drive, "pai": pai, "nome": nome, "conflito": conflito, "dados": b""}
            return httpx.Response(200, json={"uploadUrl": f"https://upload.fake/{sid}"})

        m = re.fullmatch(r"/v1.0/drives/([^/]+)/items/([^/]+)/(children|content)", path)
        if not m:
            return httpx.Response(404)
        drive, iid, acao = m.groups()
        if (drive, iid) not in self.itens:
            return httpx.Response(404)
        if acao == "content":
            it = self.itens[(drive, iid)]
            return httpx.Response(200, content=it["conteudo"]) if it["conteudo"] is not None else httpx.Response(404)
        if req.method == "POST":
            corpo = json.loads(req.content)
            if self.achar(drive, iid, corpo["name"]):
                return httpx.Response(409)
            nid = self._novo(drive, iid, corpo["name"], pasta=True)
            return httpx.Response(201, json=self._json_item(self.itens[(drive, nid)]))
        filhos = [self._json_item(it) for it in self.itens.values() if it["drive"] == drive and it["pai"] == iid]
        inicio = int(parse_qs(req.url.query.decode()).get("skip", ["0"])[0])
        pagina = {"value": filhos[inicio : inicio + self.PAGINA]}
        if inicio + self.PAGINA < len(filhos):
            pagina["@odata.nextLink"] = f"https://graph.microsoft.com/v1.0/drives/{drive}/items/{iid}/children?skip={inicio + self.PAGINA}"
        return httpx.Response(200, json=pagina)

    def _bloco(self, req):
        s = self.sessoes[req.url.path.strip("/")]
        ini, fim, total = map(int, re.match(r"bytes (\d+)-(\d+)/(\d+)", req.headers["content-range"]).groups())
        assert ini == len(s["dados"]) and fim - ini + 1 == len(req.content)
        s["dados"] += req.content
        if len(s["dados"]) < total:
            return httpx.Response(202, json={"nextExpectedRanges": [f"{len(s['dados'])}-"]})
        return self._gravar(s["drive"], s["pai"], s["nome"], s["dados"], s["conflito"])
