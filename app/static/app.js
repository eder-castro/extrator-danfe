"use strict";

/* ===================== configuração ===================== */
const POR_REQUISICAO = 20;      // arquivos por requisição de upload
const UPLOADS_SIMULTANEOS = 3;  // requisições de upload em paralelo (controle no navegador)
const INTERVALO_CONSULTA = 1500;
const MAX_LINHAS_LISTA = 400;
const EXT_ACEITAS = [".xml", ".pdf", ".zip"];

let CSRF = "";
const estado = {
  loteId: null,
  arquivos: new Map(),   // id -> {nome, status, mensagem}
  recusados: [],
  enviando: false,
  totalParaEnviar: 0,
  enviados: 0,
  ultimaConsulta: "",
  maiorId: 0,
  filtro: "todos",
  timer: null,
};

const $ = (s) => document.querySelector(s);

/* ===================== utilidades ===================== */
function toast(msg, erro = false, ms = 5000) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (erro ? " erro" : "");
  t.hidden = false;
  clearTimeout(t._h);
  t._h = setTimeout(() => (t.hidden = true), ms);
}

async function api(url, opcoes = {}) {
  const headers = Object.assign({ "X-CSRF-Token": CSRF }, opcoes.headers || {});
  const resp = await fetch(url, Object.assign({}, opcoes, { headers, credentials: "same-origin" }));
  if (resp.status === 401) {
    toast("Sua sessão expirou. Você será levado para a tela de login…", true);
    setTimeout(() => (location.href = "/login"), 2000);
    throw new Error("sessao");
  }
  if (!resp.ok) {
    let detalhe = "Ocorreu um erro. Tente novamente.";
    try { detalhe = (await resp.json()).detail || detalhe; } catch (_) {}
    const e = new Error(detalhe);
    e.status = resp.status;
    throw e;
  }
  return resp;
}

const esperar = (ms) => new Promise((r) => setTimeout(r, ms));
const extensao = (nome) => (nome.match(/\.[^./]+$/) || [""])[0].toLowerCase();

/* ===================== abas ===================== */
document.querySelectorAll(".aba").forEach((b) =>
  b.addEventListener("click", () => {
    document.querySelectorAll(".aba").forEach((x) => x.classList.toggle("ativa", x === b));
    document.querySelectorAll(".painel").forEach((p) => (p.hidden = p.id !== "aba-" + b.dataset.aba));
    if (b.dataset.aba === "historico") carregarHistorico();
    if (b.dataset.aba === "exportar") carregarEstatisticas();
  })
);

/* ===================== coleta de arquivos (inclui pastas) ===================== */
function lerEntradasDiretorio(leitor) {
  return new Promise((ok, erro) => leitor.readEntries(ok, erro));
}

async function percorrer(entrada, saida) {
  if (entrada.isFile) {
    const arquivo = await new Promise((ok, erro) => entrada.file(ok, erro));
    saida.push({ arquivo, nome: entrada.fullPath.replace(/^\//, "") });
  } else if (entrada.isDirectory) {
    const leitor = entrada.createReader();
    // readEntries devolve no máximo ~100 itens por chamada: repetir até vir vazio
    for (;;) {
      const lote = await lerEntradasDiretorio(leitor);
      if (!lote.length) break;
      for (const e of lote) await percorrer(e, saida);
    }
  }
}

async function arquivosDoDrop(dt) {
  const saida = [];
  const entradas = [...dt.items].map((i) => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
  if (entradas.length) {
    for (const e of entradas) await percorrer(e, saida);
  } else {
    for (const f of dt.files) saida.push({ arquivo: f, nome: f.name });
  }
  return saida;
}

/* ===================== zona de arrastar ===================== */
const zona = $("#zona");
["dragenter", "dragover"].forEach((ev) =>
  zona.addEventListener(ev, (e) => { e.preventDefault(); zona.classList.add("arrastando"); })
);
["dragleave", "drop"].forEach((ev) =>
  zona.addEventListener(ev, (e) => { e.preventDefault(); zona.classList.remove("arrastando"); })
);
zona.addEventListener("drop", async (e) => {
  if (estado.enviando) return toast("Aguarde terminar o envio atual.");
  const itens = await arquivosDoDrop(e.dataTransfer);
  iniciar(itens);
});
// evita que soltar fora da zona abra o arquivo no navegador
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => e.preventDefault());

for (const id of ["#input-pasta", "#input-arquivos"]) {
  $(id).addEventListener("change", (e) => {
    const itens = [...e.target.files].map((f) => ({ arquivo: f, nome: f.webkitRelativePath || f.name }));
    e.target.value = "";
    iniciar(itens);
  });
}

/* ===================== envio ===================== */
async function iniciar(itens) {
  const validos = itens.filter((i) => EXT_ACEITAS.includes(extensao(i.nome)));
  const outros = itens.length - validos.length;
  if (!validos.length) {
    return toast(
      itens.length
        ? "Nenhum XML, PDF ou ZIP encontrado no que você arrastou."
        : "Nenhum arquivo encontrado.",
      true
    );
  }
  if (outros) toast(`${outros} arquivo(s) foram ignorados por não serem XML, PDF ou ZIP.`);

  // Se já existe um envio concluído na tela, "Enviar mais" cria um novo lote
  if (!estado.loteId || !estado.enviando) {
    try {
      const r = await api("/api/lotes", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ nome: nomeDoLote(validos) }),
      });
      const lote = await r.json();
      reiniciarEstado(lote.id);
    } catch (e) {
      if (e.message !== "sessao") toast(e.message, true);
      return;
    }
  }

  estado.enviando = true;
  estado.totalParaEnviar += validos.length;
  zona.classList.add("desativada");
  $("#progresso").hidden = false;
  $("#btn-novo").hidden = true;
  agendarConsulta();
  render();

  const pacotes = [];
  for (let i = 0; i < validos.length; i += POR_REQUISICAO) pacotes.push(validos.slice(i, i + POR_REQUISICAO));

  let proximo = 0;
  const trabalhador = async () => {
    while (proximo < pacotes.length) {
      const pacote = pacotes[proximo++];
      await enviarPacote(pacote);
      estado.enviados += pacote.length;
      render();
    }
  };
  await Promise.all(Array.from({ length: Math.min(UPLOADS_SIMULTANEOS, pacotes.length) }, trabalhador));
  estado.enviando = false;
  render();
}

function nomeDoLote(itens) {
  const pasta = itens[0].nome.includes("/") ? itens[0].nome.split("/")[0] : "";
  const data = new Date().toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" });
  return pasta ? `Pasta "${pasta}" – ${data}` : `${itens.length} arquivo(s) – ${data}`;
}

async function enviarPacote(pacote) {
  for (let tentativa = 1; ; tentativa++) {
    const form = new FormData();
    pacote.forEach((i) => form.append("arquivos", i.arquivo, i.nome));
    try {
      const r = await api(`/api/lotes/${estado.loteId}/arquivos`, { method: "POST", body: form });
      const dados = await r.json();
      dados.aceitos.forEach((a) => {
        estado.arquivos.set(a.id, a);
        estado.maiorId = Math.max(estado.maiorId, a.id);
      });
      estado.recusados.push(...dados.recusados);
      return;
    } catch (e) {
      if (e.message === "sessao") throw e;
      if (e.status === 429) {
        // servidor pediu para esperar (fila cheia): tenta de novo sem desistir
        $("#texto-progresso").textContent = "Servidor ocupado processando suas notas. Continuando em instantes…";
        await esperar(5000);
        continue;
      }
      if (tentativa >= 4) {
        pacote.forEach((i) =>
          estado.recusados.push({ nome: i.nome, motivo: "Falha ao enviar (verifique sua internet). " + e.message })
        );
        return;
      }
      await esperar(1500 * tentativa);
    }
  }
}

function reiniciarEstado(loteId) {
  clearTimeout(estado.timer);
  Object.assign(estado, {
    loteId, arquivos: new Map(), recusados: [], enviando: false, totalParaEnviar: 0,
    enviados: 0, ultimaConsulta: "", maiorId: 0,
  });
  $("#btn-excel").disabled = true;
}

/* ===================== acompanhamento ===================== */
function agendarConsulta() {
  clearTimeout(estado.timer);
  estado.timer = setTimeout(consultar, INTERVALO_CONSULTA);
}

async function consultar() {
  if (!estado.loteId) return;
  try {
    const params = new URLSearchParams();
    if (estado.ultimaConsulta) {
      params.set("alterados_desde", estado.ultimaConsulta);
      params.set("apos_id", estado.maiorId);
    }
    const r = await api(`/api/lotes/${estado.loteId}?${params}`);
    const dados = await r.json();
    estado.ultimaConsulta = dados.servidor_agora;
    dados.arquivos.forEach((a) => {
      estado.arquivos.set(a.id, a);
      estado.maiorId = Math.max(estado.maiorId, a.id);
    });
  } catch (e) {
    if (e.message === "sessao") return;
  }
  render();
  if (estado.enviando || pendentes() > 0) agendarConsulta();
}

function pendentes() {
  let n = 0;
  for (const a of estado.arquivos.values()) if (a.status === "pendente" || a.status === "processando") n++;
  return n;
}

/* ===================== desenho da tela ===================== */
const ICONES = {
  pendente: "⏳", processando: "🔄", ok: "✅", atualizada: "✅", duplicada: "🔁", erro: "❌", ignorado: "⚠️", recusado: "🚫",
};
const ROTULOS = {
  pendente: "Aguardando…", processando: "Lendo…", duplicada: "Já existia", ignorado: "Ignorado",
};

let renderAgendado = false;
function render() {
  if (renderAgendado) return;
  renderAgendado = true;
  requestAnimationFrame(() => { renderAgendado = false; desenhar(); });
}

function desenhar() {
  const c = { ok: 0, dup: 0, erro: 0, esp: 0 };
  for (const a of estado.arquivos.values()) {
    if (a.status === "ok" || a.status === "atualizada") c.ok++;
    else if (a.status === "duplicada") c.dup++;
    else if (a.status === "erro" || a.status === "ignorado") c.erro++;
    else c.esp++;
  }
  c.erro += estado.recusados.length;
  const aindaNaoEnviados = Math.max(0, estado.totalParaEnviar - estado.enviados);
  c.esp += aindaNaoEnviados;

  $("#c-ok").textContent = c.ok;
  $("#c-dup").textContent = c.dup;
  $("#c-erro").textContent = c.erro;
  $("#c-esp").textContent = c.esp;

  const total = estado.totalParaEnviar || 1;
  const prontos = total - c.esp;
  const pct = Math.round((prontos / total) * 100);
  const concluido = !estado.enviando && c.esp === 0 && estado.totalParaEnviar > 0;

  $("#barra-preench").style.width = pct + "%";
  $("#barra-preench").classList.toggle("completa", concluido);

  if (estado.enviando) {
    $("#titulo-progresso").textContent = "Enviando suas notas…";
    $("#texto-progresso").textContent =
      `Enviados ${estado.enviados} de ${estado.totalParaEnviar} arquivos. Não feche esta página.`;
  } else if (!concluido) {
    $("#titulo-progresso").textContent = "Lendo suas notas…";
    $("#texto-progresso").textContent = `${prontos} de ${estado.totalParaEnviar} prontos (${pct}%).`;
  } else {
    $("#titulo-progresso").textContent = "Pronto! 🎉";
    $("#texto-progresso").textContent =
      `${estado.totalParaEnviar} arquivo(s) verificados.` + (c.erro ? " Veja abaixo os que tiveram problema." : "");
  }

  $("#btn-excel").disabled = !concluido || c.ok + c.dup === 0;
  $("#dica-excel").textContent = concluido
    ? (c.ok + c.dup ? "A planilha tem as abas Notas, Itens, Duplicatas e Ocorrências." : "Nenhuma nota foi lida neste envio.")
    : "O botão libera quando a leitura terminar.";
  $("#btn-novo").hidden = !concluido;
  zona.classList.toggle("desativada", !concluido && estado.totalParaEnviar > 0);

  desenharLista();
}

function desenharLista() {
  const linhas = [];
  for (const r of estado.recusados) linhas.push({ nome: r.nome, status: "recusado", mensagem: r.motivo, ordem: 0 });
  for (const a of estado.arquivos.values()) {
    const problema = a.status === "erro" || a.status === "ignorado";
    const aviso = a.mensagem && a.mensagem.includes("Atenção:");
    linhas.push({ ...a, ordem: problema ? 0 : aviso ? 1 : 2, aviso });
  }
  const filtradas = estado.filtro === "problemas"
    ? linhas.filter((l) => l.ordem < 2)
    : linhas;
  filtradas.sort((a, b) => a.ordem - b.ordem);

  const ul = $("#lista");
  ul.replaceChildren(
    ...filtradas.slice(0, MAX_LINHAS_LISTA).map((l) => {
      const li = document.createElement("li");
      const cls = l.status === "recusado" ? "erro" : l.aviso ? "aviso" : l.status;
      li.className = cls;
      const ic = document.createElement("span");
      ic.className = "ic";
      ic.textContent = l.aviso ? "⚠️" : ICONES[l.status] || "•";
      const corpo = document.createElement("div");
      const nome = document.createElement("div");
      nome.className = "nome";
      nome.textContent = l.nome;
      const msg = document.createElement("div");
      msg.className = "msg";
      msg.textContent = l.mensagem || ROTULOS[l.status] || "";
      corpo.append(nome, msg);
      li.append(ic, corpo);
      return li;
    })
  );
  if (!filtradas.length && estado.filtro === "problemas") {
    const li = document.createElement("li");
    li.textContent = "Nenhum problema até agora 👍";
    ul.append(li);
  }
  const mais = $("#lista-mais");
  mais.hidden = filtradas.length <= MAX_LINHAS_LISTA;
  mais.textContent = `Mostrando ${MAX_LINHAS_LISTA} de ${filtradas.length}. A lista completa está na aba "Ocorrências" da planilha.`;
}

document.querySelectorAll(".filtro").forEach((b) =>
  b.addEventListener("click", () => {
    estado.filtro = b.dataset.filtro;
    document.querySelectorAll(".filtro").forEach((x) => x.classList.toggle("ativo", x === b));
    desenharLista();
  })
);

$("#btn-excel").addEventListener("click", () => baixar(`/api/lotes/${estado.loteId}/excel`));
$("#btn-novo").addEventListener("click", () => {
  reiniciarEstado(null);
  $("#progresso").hidden = true;
  zona.classList.remove("desativada");
  zona.scrollIntoView({ behavior: "smooth" });
});

window.addEventListener("beforeunload", (e) => {
  if (estado.enviando) { e.preventDefault(); e.returnValue = ""; }
});

/* ===================== download ===================== */
async function baixar(url) {
  try {
    toast("Gerando a planilha…", false, 3000);
    const r = await api(url);
    const blob = await r.blob();
    const nome = (r.headers.get("Content-Disposition") || "").match(/filename="(.+?)"/)?.[1] || "notas.xlsx";
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = nome;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  } catch (e) {
    if (e.message !== "sessao") toast(e.message, true);
  }
}

/* ===================== histórico ===================== */
async function carregarHistorico() {
  const tb = $("#tabela-historico");
  try {
    const lotes = await (await api("/api/lotes")).json();
    if (!lotes.length) {
      tb.innerHTML = '<tr><td colspan="6" class="vazio">Você ainda não enviou nenhuma nota.</td></tr>';
      return;
    }
    tb.replaceChildren(
      ...lotes.map((l) => {
        const c = l.contagem;
        const tr = document.createElement("tr");
        const cel = (txt, cls) => {
          const td = document.createElement("td");
          td.textContent = txt;
          if (cls) td.className = cls;
          return td;
        };
        const andamento = (c.pendente || 0) + (c.processando || 0);
        tr.append(
          cel(l.nome + (andamento ? ` (lendo… ${andamento} restantes)` : "")),
          cel(new Date(l.criado_em).toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" })),
          cel((c.ok || 0) + (c.atualizada || 0), "num"),
          cel(c.duplicada || 0, "num"),
          cel((c.erro || 0) + (c.ignorado || 0), "num")
        );
        const td = document.createElement("td");
        const b = document.createElement("button");
        b.className = "botao secundario";
        b.textContent = "⬇️ Planilha";
        b.onclick = () => baixar(`/api/lotes/${l.id}/excel`);
        td.append(b);
        tr.append(td);
        return tr;
      })
    );
  } catch (e) {
    if (e.message !== "sessao") toast(e.message, true);
  }
}

/* ===================== exportar por período ===================== */
async function carregarEstatisticas() {
  try {
    const e = await (await api("/api/estatisticas")).json();
    const valor = e.valor_total.toLocaleString("pt-BR", { style: "currency", currency: "BRL" });
    $("#estatisticas").textContent = `Hoje o sistema tem ${e.total_notas} nota(s), somando ${valor}.`;
  } catch (_) {}
}

(function datasPadrao() {
  const hoje = new Date();
  const ini = new Date(hoje.getFullYear(), hoje.getMonth(), 1);
  const iso = (d) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  $("#data-inicio").value = iso(ini);
  $("#data-fim").value = iso(hoje);
})();

$("#form-exportar").addEventListener("submit", (e) => {
  e.preventDefault();
  const p = new URLSearchParams({ inicio: $("#data-inicio").value, fim: $("#data-fim").value });
  baixar(`/api/exportar?${p}`);
});

/* ===================== OneDrive ===================== */
const fmtDataHora = (iso) =>
  iso ? new Date(iso.endsWith("Z") ? iso : iso + "Z").toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" }) : "";

function linha(id, texto, classe = "") {
  const li = $(id);
  li.className = classe;
  li.replaceChildren();
  if (typeof texto === "string") li.textContent = texto;
  else if (texto) li.append(...texto);
}

async function carregarOneDrive() {
  let st;
  try { st = await (await api("/api/onedrive/status")).json(); } catch (_) { return; }
  const cartao = $("#cartao-onedrive");
  if (!st.configurado) { cartao.hidden = true; return; }
  cartao.hidden = false;
  $("#od-pasta").textContent = st.pasta;
  $("#btn-sync").hidden = !st.conectado;
  $("#btn-conectar").hidden = st.conectado || !st.admin;

  if (!st.conectado) {
    linha("#od-conexao", st.admin
      ? "O OneDrive ainda não está conectado. Clique em “Conectar OneDrive” e entre com a conta dona da pasta Rede Lotus."
      : "O OneDrive ainda não foi conectado. Avise o administrador.", "alerta-txt");
    linha("#od-ultima", "");
    linha("#od-planilha", "");
    return;
  }

  const partes = [`✅ Conectado à conta ${st.conta}.`];
  if (st.admin) {
    const b = document.createElement("button");
    b.className = "link";
    b.textContent = "Trocar conta";
    b.onclick = () => (location.href = "/onedrive/conectar");
    partes.push(" ", b);
  }
  linha("#od-conexao", partes.map((p) => (typeof p === "string" ? document.createTextNode(p) : p)), "ok");

  let ultima = st.sync_ultima ? `Última leitura da pasta: ${fmtDataHora(st.sync_ultima)}.` : "A pasta ainda não foi lida.";
  if (st.sync_auto_minutos > 0) ultima += ` Leitura automática a cada ${st.sync_auto_minutos} min.`;
  linha("#od-ultima", ultima);

  const nome = st.planilha_caminho.split("/").pop();
  const link = () => {
    if (!st.planilha_url) return document.createTextNode(nome);
    const a = document.createElement("a");
    a.href = st.planilha_url; a.target = "_blank"; a.rel = "noopener"; a.textContent = nome;
    return a;
  };
  const t = (x) => document.createTextNode(x);
  if (st.planilha_status === "pendente") {
    linha("#od-planilha", [t("⏳ Atualizando a planilha "), link(), t(" no OneDrive…")]);
  } else if (st.planilha_status === "em_uso" || st.planilha_status === "erro") {
    linha("#od-planilha", [t("⚠️ Planilha "), link(), t(": " + st.planilha_msg)],
      st.planilha_status === "erro" ? "erro-txt" : "alerta-txt");
  } else if (st.planilha_atualizada_em) {
    linha("#od-planilha", [t("📊 Planilha "), link(), t(` atualizada em ${fmtDataHora(st.planilha_atualizada_em)} (${st.planilha_notas} notas).`)]);
  } else {
    linha("#od-planilha", "");
  }
}

$("#btn-sync").addEventListener("click", async () => {
  if (estado.enviando || pendentes() > 0) return toast("Aguarde terminar a leitura atual.");
  const b = $("#btn-sync");
  b.disabled = true;
  b.textContent = "🔎 Procurando notas novas…";
  try {
    const r = await api("/api/onedrive/sincronizar", { method: "POST" });
    const d = await r.json();
    if (!d.novos) {
      toast(`Nenhuma nota nova na pasta (${d.total_na_pasta} arquivo(s) já lidos).`);
    } else {
      reiniciarEstado(d.lote_id);
      estado.totalParaEnviar = d.novos;
      estado.enviados = d.novos;
      $("#progresso").hidden = false;
      $("#btn-novo").hidden = true;
      toast(`${d.novos} nota(s) nova(s) encontrada(s). Lendo…`);
      consultar();
    }
    if (d.grandes_demais) toast(`${d.grandes_demais} arquivo(s) foram ignorados por serem grandes demais.`, true);
  } catch (e) {
    if (e.message !== "sessao") toast(e.message, true, 8000);
  } finally {
    b.disabled = false;
    b.textContent = "🔄 Ler notas novas";
    carregarOneDrive();
  }
});

/* ===================== início ===================== */
(async function () {
  try {
    const me = await (await api("/api/me")).json();
    CSRF = me.csrf;
    $("#nome-usuario").textContent = me.nome;
  } catch (_) {}
  const q = new URLSearchParams(location.search);
  if (q.get("onedrive_ok")) toast(q.get("onedrive_ok"));
  if (q.get("onedrive_erro")) toast(q.get("onedrive_erro"), true, 10000);
  if (q.toString()) history.replaceState(null, "", "/");
  carregarOneDrive();
  setInterval(carregarOneDrive, 10000);
})();
