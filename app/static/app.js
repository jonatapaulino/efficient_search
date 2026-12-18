const API = "/api/v1";
let docPage = 1, docPages = 1;
let secretariasCache = [];
let secsLoaded = false, folhaOpcoesLoaded = false;

const $ = (id) => document.getElementById(id);
// Escapa texto vindo de fora (URLs e nomes raspados, rótulos das APIs) antes de
// entrar em innerHTML — sem isso um link malicioso numa página raspada virava
// código rodando dentro do painel.
const esc = (t) =>
  String(t ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtDate = (s) => (s ? new Date(s).toLocaleString("pt-BR") : "—");
const fmtBytes = (n) => {
  if (n == null) return "—";
  const u = [["TB", 1e12], ["GB", 1e9], ["MB", 1e6], ["KB", 1e3]].find(([, v]) => n >= v);
  return u ? (n / u[1]).toLocaleString("pt-BR", { maximumFractionDigits: 1 }) + " " + u[0] : n + " B";
};
const ROTULOS = { RUNNING: "Em andamento", COMPLETED: "Concluído", FAILED: "Falhou", CANCELLED: "Cancelado", SUCCESS: "Sucesso", PENDING: "Pendente", SEM_DADOS: "Sem dados", DESCARTADO: "Descartado" };
const badge = (st) => `<span class="badge ${esc(st)}">${esc(ROTULOS[st] || st)}</span>`;
// icone do conjunto embutido no index.html (<svg class="sprite">): ico("check"), ico("lixo")...
const ico = (nome) => `<svg class="i" aria-hidden="true"><use href="#i-${nome}"/></svg>`;
// vazio: terminou, mas nao baixou nada -> vermelha (verde so quando entrou arquivo)
// Resultado em numeros, sempre visivel: quantos entraram, quantos falharam, quantos faltam
const chips = (baixados, falhas, semDados, total, jaExistiam = 0) => {
  if (baixados == null) return "";
  const feitos = baixados + falhas + (semDados || 0);
  const faltam = Math.max(0, (total || 0) - feitos);
  const c = (cls, icone, txt) => `<span class="chip ${cls}">${icone ? ico(icone) : ""}${txt}</span>`;
  return `<div class="chips">` +
    c(baixados ? "ok" : "zero", "check", `${num(baixados)} baixado(s)`) +
    c(falhas ? "ruim" : "zero", "x", `${num(falhas)} falha(s)`) +
    (semDados ? c("aviso", "vazio", `${num(semDados)} sem dados`) : "") +
    (jaExistiam ? c("aviso", "volta", `${num(jaExistiam)} já existiam (não baixou de novo)`) : "") +
    (faltam ? c("neutro", "ampulheta", `${num(faltam)} ainda na fila`) : "") +
    c("neutro", "", `${num(total || 0)} encontrado(s)`) + `</div>`;
};
// a barra anda por transform (CSS le --p, de 0 a 1), nao por largura
const fracao = (pct) => Math.max(0, Math.min(100, Number(pct) || 0)) / 100;
// andando = tarefa em andamento (reflexo correndo); sem isso e sem "feito", a barra fica parada onde estava
const barra = (pct, feito, vazio = false, andando = false) =>
  `<div class="barra-linha"><div class="bar"><div class="bar-fill${vazio ? " none" : feito ? " done" : andando ? " andando" : " parada"}" style="--p:${fracao(pct)}"></div></div><span class="bar-pct">${pct}%</span></div>`;

// Avisa os outros arquivos do painel (inicio.js, cena.js) que chegou um dado novo. O ultimo de cada
// nome fica guardado em painelVivo, para quem for carregado depois.
const painelVivo = (window.painelVivo = {});
function avisa(nome, dados) {
  painelVivo[nome] = dados;
  window.dispatchEvent(new CustomEvent("painel:" + nome, { detail: dados }));
}
// chama fn com o ultimo dado ja recebido (se houver) e a cada novo
function escuta(nome, fn) {
  if (nome in painelVivo) fn(painelVivo[nome]);
  window.addEventListener("painel:" + nome, (e) => fn(e.detail));
}

async function api(path, opts) {
  const r = await fetch(API + path, opts);
  if (!r.ok) {
    const body = await r.json().catch(() => ({}));
    const d = body.detail;
    // 422 do FastAPI manda uma lista de erros de validacao
    const msg = Array.isArray(d) ? d.map((x) => (x.msg || "").replace(/^Value error, /, "")).join("; ") : d;
    throw new Error(msg || `HTTP ${r.status}`);
  }
  return r.status === 204 ? null : r.json();
}

function toast(msg, err = false) {
  const el = document.createElement("div");
  el.className = "toast" + (err ? " error" : "");
  el.textContent = msg;
  $("toast").appendChild(el);
  // sai com uma animacao curta (classe .saindo) e so entao e removido; clicar dispensa na hora
  let fechado = false;
  const fecha = () => {
    if (fechado) return;
    fechado = true;
    el.classList.add("saindo");
    setTimeout(() => el.remove(), 300);
  };
  el.addEventListener("click", fecha);
  setTimeout(fecha, 4700);
}

// ---------- Janelas de confirmar e de perguntar ----------
// No lugar de confirm() e prompt() do navegador: mesma pergunta, com a cara do painel.
// confirmar({...}) -> Promise<true|false>; perguntar({...}) -> Promise<texto digitado | null se cancelou>.
// Opcoes: titulo, texto (aceita quebras de linha), sim, nao, perigo (acao que apaga ou interrompe), valor.
function abreJanela(o, comCampo) {
  const d = $("dlg");
  if (typeof d.showModal !== "function") {
    // navegador sem <dialog>: cai nas janelas nativas
    const msg = o.titulo + (o.texto ? "\n\n" + o.texto : "");
    return Promise.resolve(comCampo ? prompt(msg, o.valor ?? "") : confirm(msg));
  }
  if (d.open) return Promise.resolve(comCampo ? null : false); // ja ha uma pergunta na tela
  $("dlg-titulo").textContent = o.titulo;
  $("dlg-texto").textContent = o.texto || "";
  $("dlg-campo").hidden = !comCampo;
  $("dlg-valor").value = comCampo ? (o.valor ?? "") : "";
  $("dlg-nao").textContent = o.nao || "Cancelar";
  $("dlg-sim").textContent = o.sim || (comCampo ? "Salvar" : "Confirmar");
  $("dlg-sim").className = o.perigo ? "perigo-cheio" : "primary";
  $("dlg-ico").setAttribute("href", o.perigo ? "#i-alerta" : comCampo ? "#i-lapis" : "#i-info");
  d.classList.toggle("perigo", !!o.perigo);
  d.returnValue = "";
  return new Promise((resolve) => {
    d.addEventListener("close", () => {
      const sim = d.returnValue === "sim";
      resolve(comCampo ? (sim ? $("dlg-valor").value : null) : sim);
    }, { once: true });
    d.showModal();
    // pergunta: cursor no campo; acao perigosa: foco em "cancelar" (Enter nao apaga nada sem querer)
    if (comCampo) { $("dlg-valor").focus(); $("dlg-valor").select(); }
    else (o.perigo ? $("dlg-nao") : $("dlg-sim")).focus();
  });
}
const confirmar = (o) => abreJanela(o, false);
const perguntar = (o) => abreJanela(o, true);
// a mesma pergunta nos dois lugares em que da para cancelar uma tarefa. Os botoes dizem o que
// fazem ("Cancelar tarefa" / "Voltar"): um "Cancelar" solto ficaria ambiguo nesta janela.
const confirmaCancelar = () => confirmar({
  titulo: "Cancelar esta tarefa?", texto: "O que já foi baixado é mantido.",
  sim: "Cancelar tarefa", nao: "Voltar", perigo: true,
});
$("dlg-nao").addEventListener("click", () => $("dlg").close("nao"));
// clique fora da janela (no fundo desfocado) cancela
$("dlg").addEventListener("mousedown", (e) => { if (e.target === $("dlg")) $("dlg").close("nao"); });

// ---------- Transicoes de tela ----------
// Onde o navegador sabe (View Transitions), a tela antiga se transforma na nova em vez de trocar seca.
// de: elemento que cresce; para: funcao que devolve, ja na tela nova, o elemento em que ele se transforma.
// Um clique no meio do caminho nao espera: a transicao anterior e encerrada e a nova comeca.
const menosMovimento = window.matchMedia("(prefers-reduced-motion: reduce)");
let trocaAtual = 0;
function transforma(muda, { de = null, para = null, tipo = "secao" } = {}) {
  if (!document.startViewTransition || menosMovimento.matches || document.hidden) { muda(); return null; }
  const vez = ++trocaAtual;
  const raiz = document.documentElement;
  if (de) de.style.viewTransitionName = "abre-bloco";
  raiz.dataset.troca = tipo;
  let alvo = null;
  const t = document.startViewTransition(() => {
    if (de) de.style.viewTransitionName = "";
    muda();
    alvo = de && para ? para() : null;
    if (alvo) alvo.style.viewTransitionName = "abre-bloco";
  });
  t.ready.catch(() => {}); // interrompida por outra: normal
  const limpa = () => {
    if (alvo) alvo.style.viewTransitionName = "";
    if (vez === trocaAtual) delete raiz.dataset.troca;
  };
  t.finished.then(limpa, limpa);
  return t;
}

// ---------- Tema (automático / claro / escuro) ----------

(function iniciaTema() {
  const grupo = $("tema");
  const marcado = () => (grupo.querySelector("input:checked") || {}).value || "auto";
  let escolha = "auto";
  try { escolha = localStorage.getItem("tema") || "auto"; } catch (e) {}
  const opcao = [...grupo.querySelectorAll("input")].find((i) => i.value === escolha);
  if (opcao) opcao.checked = true;
  grupo.addEventListener("change", () => {
    const novo = marcado();
    try { localStorage.setItem("tema", novo); } catch (e) {}
    // o tema novo se abre em circulo a partir do botao clicado
    const t = transforma(() => aplicarTema(novo), { tipo: "tema" });
    if (!t) return;
    const b = grupo.querySelector("input:checked").getBoundingClientRect();
    const x = b.left + b.width / 2, y = b.top + b.height / 2;
    const raio = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
    t.ready.then(() => document.documentElement.animate(
      { clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${raio}px at ${x}px ${y}px)`] },
      { duration: 520, easing: "cubic-bezier(0.32, 0.72, 0, 1)", pseudoElement: "::view-transition-new(root)" },
    )).catch(() => {});
  });
  // no modo automático, acompanha a mudança do sistema operacional
  window.matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => {
    if (marcado() === "auto") aplicarTema("auto");
  });
})();

// ---------- Anos do Diário Oficial (aparece só com IOEPA marcado) ----------

(function iniciaAnosDiario() {
  const atual = new Date().getFullYear();
  $("ano-ini").value = atual - 1;
  $("ano-fim").value = atual;
  $("secretaria-checks").addEventListener("change", () => {
    $("anos-diario").hidden = !document.querySelector('#secretaria-checks input[value="IOEPA"]:checked');
  });
})();

// ---------- Overview ----------

const num = (n) => (n == null || n < 0 ? "–" : Number(n).toLocaleString("pt-BR"));

async function loadOverview() {
  try {
    const r = await api("/resumo");
    avisa("resumo", r);
    $("versao").textContent = r.versao && r.versao !== "dev" ? "v" + r.versao : "versão local";
    $("api-status").textContent = "API conectada";
    $("api-status").className = "pill on";

    // Coleta agora: o que esta rodando e em que ponto
    const ag = r.agora, f = r.fila;
    const titulo = $("agora-titulo");
    titulo.classList.remove("ok");
    $("agora-barra").hidden = true;
    // .rodando acende o icone do cartao (ver style.css)
    $("card-agora").classList.toggle("rodando", ag.length > 0);
    if (ag.length) {
      const a = ag.find((x) => x.nome === f.atual) || ag[0];
      titulo.textContent = a.nome + (ag.length > 1 ? `  (+${ag.length - 1} tarefa${ag.length > 2 ? "s" : ""})` : "");
      $("agora-detalhe").textContent = a.total > 1
        ? `${num(a.feitos)} de ${num(a.total)} partes · ${a.percentual ?? 0}%`
        : "em andamento — parte única grande (pode levar um tempo sem a barra andar)";
      if (a.total > 1) {
        $("agora-barra").hidden = false;
        $("agora-barra-fill").style.setProperty("--p", fracao(a.percentual));
      }
    } else if (f.aguardando) {
      titulo.textContent = "Iniciando a próxima coleta da fila…";
      $("agora-detalhe").textContent = "começa em até 1 minuto";
    } else {
      titulo.textContent = "Nada rodando — tudo concluído";
      titulo.classList.add("ok"); // o CSS poe o visto na frente
      $("agora-detalhe").textContent = "pode pedir uma nova coleta";
    }

    // Fila de coletas
    if (!f.total) {
      $("fila-resumo").textContent = "vazia";
      $("fila-detalhe").textContent = "use “Pôr na fila” em Dados abertos";
    } else if (f.posicao_atual) {
      $("fila-resumo").textContent = `${f.posicao_atual}ª de ${f.total}`;
      $("fila-detalhe").textContent = `${f.terminadas} concluída(s) · ${f.aguardando} esperando` + (f.falharam ? ` · ${f.falharam} com falha` : "");
    } else {
      $("fila-resumo").textContent = f.aguardando ? `${f.aguardando} esperando` : `${f.terminadas} de ${f.total}`;
      $("fila-detalhe").textContent = f.aguardando ? "" : "fila terminada" + (f.falharam ? ` · ${f.falharam} com falha` : "");
    }

    // Arquivos guardados e espaco
    const g = r.guardado;
    $("guardado-n").textContent = num(g.arquivos);
    $("guardado-tam").textContent = g.bytes == null ? "" : fmtBytes(g.bytes);
    $("espaco-livre").textContent = g.livre_bytes == null ? "–" : fmtBytes(g.livre_bytes);

    $("docs-24h").textContent = `${num(r.ultimas_24h.baixados)} baixados · ${num(r.ultimas_24h.falhas)} falhas`;
    $("docs-fail").textContent = num(r.falhas.total);
    const naFila = r.falhas.na_fila_de_erros;
    $("falhas-detalhe").textContent = naFila > 0 ? `${num(naFila)} esperando nova tentativa` : "";
    $("btn-falhas").hidden = !(r.falhas.total > 0 || naFila > 0);
    $("card-falhas").classList.toggle("tem-falha", r.falhas.total > 0); // o cartao muda de tom
    if (Date.now() - versaoVistaEm > 10 * 60 * 1000) verificaVersao(r.versao);

    // detalhes tecnicos
    const t = r.tecnico;
    $("q-discovery").textContent = num(t.fila_descoberta);
    $("q-download").textContent = num(t.fila_download);
    $("q-dead").textContent = num(t.fila_erros);
    $("jobs-running").textContent = num(t.tarefas_rodando);
    $("sem-dados").textContent = num(r.sem_dados);
  } catch (e) {
    $("api-status").textContent = "API desconectada";
    $("api-status").className = "pill off";
    avisa("semApi", true);
  }
  // primeira resposta (ou falha) chegou: saem os blocos de "carregando" dos cartoes
  document.body.classList.add("pronto");
}

// ---------- Efeitos dos cartoes ----------
// luz que acompanha o ponteiro (o CSS le --mx e --my no cartao)
$("overview-cards").addEventListener("pointermove", (e) => {
  const c = e.target.closest(".card");
  if (!c) return;
  const r = c.getBoundingClientRect();
  c.style.setProperty("--mx", `${Math.round(e.clientX - r.left)}px`);
  c.style.setProperty("--my", `${Math.round(e.clientY - r.top)}px`);
});
// numero que muda numa recarga da um pulinho (nao na primeira carga, quando sai do traco inicial)
new MutationObserver((mudancas) => mudancas.forEach((m) => {
  const el = m.target;
  if (!el.classList || !el.classList.contains("card-value")) return;
  const antes = [...m.removedNodes].map((n) => n.textContent).join("");
  if (antes === "–" || antes === el.textContent) return;
  el.classList.remove("mudou");
  void el.offsetWidth; // reinicia a animacao
  el.classList.add("mudou");
})).observe($("overview-cards"), { childList: true, subtree: true });

// ---------- Versao: avisa quando ha uma nova publicada ----------
let versaoVistaEm = 0;
async function verificaVersao(atual) {
  versaoVistaEm = Date.now();
  try {
    const v = await api("/versao");
    const el = $("versao");
    if (v.nova_disponivel) {
      el.outerHTML = `<a id="versao" class="pill nova" href="${esc(v.url)}" target="_blank" rel="noopener"
        title="Versão nova publicada. Para instalar, peça ao administrador do servidor: ./deploy/atualizar.sh">v${esc(v.atual)} → v${esc(v.ultima)} disponível</a>`;
    }
  } catch (e) { /* sem internet no servidor: segue sem o aviso */ }
}

// ---------- Paginacao generica das listas longas ----------
const _pag = {};
// devolve so a fatia da pagina atual e desenha "anterior / proximo" logo depois do elemento `ancora`
function fatia(chave, itens, porPag, ancora, redesenha) {
  const st = _pag[chave] || (_pag[chave] = { p: 0 });
  const n = Math.max(1, Math.ceil(itens.length / porPag));
  st.p = Math.min(Math.max(st.p, 0), n - 1);
  let el = document.getElementById("pag-" + chave);
  if (!el) {
    el = document.createElement("div");
    el.id = "pag-" + chave;
    el.className = "pagination";
    ancora.insertAdjacentElement("afterend", el);
    el.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-d]");
      if (b && !b.disabled) { st.p += Number(b.dataset.d); el._redesenha(); }
    });
  }
  el._redesenha = redesenha;
  el.hidden = itens.length <= porPag;
  el.innerHTML = `<button type="button" class="mini" data-d="-1" ${st.p === 0 ? "disabled" : ""}>${ico("seta-esq")}anterior</button>` +
    `<span>${st.p * porPag + 1}–${Math.min(itens.length, (st.p + 1) * porPag)} de ${itens.length}</span>` +
    `<button type="button" class="mini" data-d="1" ${st.p >= n - 1 ? "disabled" : ""}>próximo${ico("seta-dir")}</button>`;
  return itens.slice(st.p * porPag, (st.p + 1) * porPag);
}

// ---------- Falhas: ver o motivo, tentar de novo, descartar ----------
const postJson = (path, body) =>
  api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });

let falhasDados = null;
async function loadFalhas() {
  falhasDados = await api("/falhas");
  desenhaFalhas();
}

function desenhaFalhas() {
  const f = falhasDados;
  $("falhas-resumo").textContent = !f.total
    ? "Nenhuma falha."
    : `${num(f.total)} falha(s): ${num(f.refaziveis)} podem dar certo tentando de novo · ${num(f.permanentes)} são link quebrado ou não-PDF (não adianta tentar).`;
  $("falhas-refazer").disabled = !f.refaziveis && !(f.fila_erros > 0);
  const linhaPaginas = f.fila_erros > 0
    ? `<tr><td class="nowrap"><b>Portais</b></td><td>Páginas de portal que não responderam (esgotaram as tentativas automáticas)</td>` +
      `<td class="num">${num(f.fila_erros)}</td><td></td>` +
      `<td class="nowrap"><button type="button" class="mini" data-acao="paginas-refazer">tentar de novo</button> ` +
      `<button type="button" class="mini perigo" data-acao="paginas-descartar">descartar</button></td></tr>`
    : "";
  $("falhas-descartar-perm").disabled = !f.permanentes;
  $("falhas-tbody").innerHTML = f.grupos.length ? fatia("falhas", f.grupos, 10, $("falhas-tbody").closest(".tabela-rolavel"), desenhaFalhas).map((g) => {
    const ex = g.exemplos[0];
    const dados = `data-fonte="${esc(g.fonte)}" data-motivo="${esc(g.motivo)}" data-perm="${g.permanente}"`;
    return `<tr><td class="nowrap"><b>${esc(g.fonte_nome)}</b></td>` +
      `<td>${esc(g.motivo_texto)}${g.permanente ? ' <span class="tag-perm">(não adianta tentar)</span>' : ""}</td>` +
      `<td class="num">${num(g.quantidade)}</td>` +
      `<td class="url" title="${esc(ex ? ex.url : "")}">${ex ? esc(ex.url) : ""}</td>` +
      `<td class="nowrap"><button type="button" class="mini" data-acao="refazer" ${dados}>tentar de novo</button> ` +
      `<button type="button" class="mini perigo" data-acao="descartar" ${dados}>descartar</button></td></tr>`;
  }).join("") + linhaPaginas : (linhaPaginas || '<tr><td colspan="5" class="empty">sem falhas</td></tr>');
}

function abreFalhas() {
  loadFalhas().catch((e) => toast(e.message, true));
  // o cartao "Falhas" cresce ate virar a lista, na altura em que ela aparece
  const jaAberta = !$("falhas-box").hidden;
  transforma(() => {
    irPara("painel");
    $("falhas-box").hidden = false;
    $("falhas-box").scrollIntoView({ behavior: "instant", block: "start" });
  }, { de: jaAberta ? null : $("card-falhas"), para: () => $("falhas-box"), tipo: "bloco" });
}

async function refazerFalhas(corpo, descricao) {
  try {
    const r = await postJson("/falhas/refazer", corpo);
    toast(r.refeitos
      ? `${r.refeitos} ${descricao} em nova tentativa — acompanhe em “Coleta agora”`
      : "Nada para tentar de novo" + (r.paginas_reenviadas ? ` (${r.paginas_reenviadas} página(s) de portal reenviada(s))` : ""));
    loadFalhas(); loadOverview(); loadProgressoTarefas();
  } catch (err) { toast(err.message, true); }
}

async function descartarFalhas(corpo, pergunta) {
  if (!(await confirmar({
    titulo: pergunta,
    texto: "Elas saem da lista e o sistema não tenta mais. (O registro fica guardado para o sistema não baixar o mesmo link quebrado de novo.)",
    sim: "Descartar", perigo: true,
  }))) return;
  try {
    const r = await postJson("/falhas/descartar", corpo);
    toast(`${r.descartadas} falha(s) descartada(s)`);
    loadFalhas(); loadOverview();
  } catch (err) { toast(err.message, true); }
}

$("btn-falhas").addEventListener("click", abreFalhas);
$("falhas-fechar").addEventListener("click", () => transforma(
  () => {
    $("falhas-box").hidden = true;
    $("card-falhas").scrollIntoView({ behavior: "instant", block: "nearest" });
    $("btn-falhas").focus({ preventScroll: true }); // o botao de fechar sumiu: o teclado volta para quem abriu
  },
  { de: $("falhas-box"), para: () => $("card-falhas"), tipo: "bloco" },
));
$("falhas-refazer").addEventListener("click", () => refazerFalhas({}, "falha(s)"));
$("falhas-descartar-perm").addEventListener("click", () =>
  descartarFalhas({ so_permanentes: true }, "Descartar todos os links quebrados e arquivos que não são PDF?"));
$("falhas-tbody").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-acao]");
  if (!b) return;
  if (b.dataset.acao === "paginas-refazer") return refazerFalhas({ fonte: "__nenhuma__" }, "item(ns)");
  if (b.dataset.acao === "paginas-descartar") {
    if (!(await confirmar({
      titulo: "Descartar as páginas de portal que não responderam?",
      texto: "O sistema para de tentá-las agora; elas voltam a ser visitadas na próxima varredura do portal.",
      sim: "Descartar", perigo: true,
    }))) return;
    postJson("/falhas/descartar-paginas").then((r) => { toast(`${r.descartadas} página(s) descartada(s)`); loadFalhas(); loadOverview(); })
      .catch((err) => toast(err.message, true));
    return;
  }
  const corpo = { fonte: b.dataset.fonte, motivo: b.dataset.motivo, incluir_permanentes: b.dataset.perm === "true" };
  if (b.dataset.acao === "refazer") refazerFalhas(corpo, "item(ns)");
  else descartarFalhas(corpo, `Descartar estas falhas de ${b.closest("tr").querySelector("b").textContent}?`);
});

// ---------- Secretarias ----------

// profundidade em palavras (0 = só a página cadastrada)
function rotuloProfundidade(n) {
  if (n === null || n === undefined) return "padrão";
  if (n === 0) return "só a página";
  return n === 1 ? "1 nível" : `${n} níveis`;
}

async function loadSecretarias() {
  secretariasCache = await api("/secretarias");
  avisa("fontes", secretariasCache);
  desenhaSecretarias();
}

function desenhaSecretarias() {
  $("secretaria-checks").innerHTML = secretariasCache.length
    ? secretariasCache
        .map(
          (s) =>
            `<label title="${esc(s.tipo === 'crawl' || s.tipo === 'coleta' ? s.url_base : (s.sigla === 'IOEPA' ? 'Diário Oficial do Estado — escolha os anos ao lado' : 'fonte de API — use a seção Folha'))}"><input type="checkbox" value="${esc(s.sigla)}" ${
              s.is_ativa && (s.tipo === "crawl" || s.tipo === "coleta" || s.sigla === "IOEPA") ? "" : "disabled"
            }> ${esc(s.sigla)}${s.is_ativa ? "" : " (inativa)"}${s.tipo === "crawl" ? "" : s.tipo === "coleta" ? " (coleta)" : s.sigla === "IOEPA" ? " (Diário Oficial)" : " (API)"}</label>`
        )
        .join("")
    : '<span class="empty">nenhuma cadastrada</span>';
  // botao so com o lapis: o nome vai em title e aria-label
  const lapis = (dados, nome) => ` <button type="button" class="mini icone" ${dados} title="${nome}" aria-label="${nome}">${ico("lapis")}</button>`;
  $("secs-tbody").innerHTML = secretariasCache.length
    ? fatia("secs", secretariasCache, 12, $("secs-tbody").closest(".tabela-rolavel"), desenhaSecretarias)
        .map(
          (s) =>
            `<tr class="${s.is_ativa ? "" : "inativa"}"><td class="nowrap"><b>${esc(s.sigla)}</b></td>` +
            `<td class="c nowrap"><span class="badge ${s.tipo === "crawl" ? "PORTAL" : s.tipo === "coleta" ? "COLETA" : "API"}" title="${
              s.tipo === "crawl" ? "Portal: baixa os PDFs do site" : s.tipo === "coleta" ? "Coleta: API ou tabela, gera CSV"
              : s.sigla === "IOEPA" ? "Diário Oficial do Estado" : "Fonte de API (dados abertos)"
            }">${s.tipo === "crawl" ? "Portal" : s.tipo === "coleta" ? "Coleta" : s.sigla === "IOEPA" ? "Diário" : "API"}</span></td>` +
            `<td class="url" title="${esc(s.url_base)}">${
              s.tipo === "crawl" ? lapis(`data-url-id="${esc(s.id)}" data-url="${esc(s.url_base)}"`, "Editar URL")
              : s.tipo === "coleta" ? ` <button type="button" class="mini fantasma" data-coleta-id="${s.id}" title="Editar a configuração desta fonte (abre o formulário em Coletar)">${ico("lapis")}config</button>` : ""
            } ${esc(s.url_base.replace(/^https?:\/\//, ""))}</td>` +
            `<td class="c nowrap">${s.tipo === "crawl" ? `${rotuloProfundidade(s.max_depth)}${lapis(`data-depth-id="${s.id}" data-depth="${s.max_depth ?? ""}"`, "Editar profundidade")}` : '<span class="muted">—</span>'}</td>` +
            `<td class="c nowrap">${
              s.tipo === "coleta" ? (s.coleta?.modo === "arquivos" ? "arquivos"
                : s.coleta?.modo === "arquivo" ? `arquivo <span class="tag-perm" title="Esta fonte guarda o arquivo como veio do site (PDF, .zip, mapa…); não vira CSV.">(como veio do site)</span>`
                : `CSV <span class="tag-perm" title="Esta fonte só gera uma planilha CSV com a lista; NÃO baixa os arquivos que a lista cita. Para baixar arquivos (Drive, PDFs), use o tipo 'Lista de arquivos' no botão config.">(não baixa arquivos)</span>`) : s.tipo !== "crawl" ? '<span class="muted">—</span>' :
              `${s.pdf_filtro === null ? "padrão" : s.pdf_filtro === "" ? "todos" : `<code title="${esc(s.pdf_filtro)}">regex</code>`}${lapis(`data-filtro-id="${esc(s.id)}" data-filtro="${esc(s.pdf_filtro ?? "")}" data-filtro-null="${s.pdf_filtro === null}"`, "Editar filtro de PDFs")}`
            }</td>` +
            `<td class="nowrap">${
              s.tipo === "crawl" || s.tipo === "coleta" || s.sigla === "IOEPA"
                ? `<input type="checkbox" data-agenda-id="${s.id}" ${s.agendada ? "checked" : ""} title="Raspar todo dia" aria-label="Raspar ${esc(s.sigla)} todo dia"> ` +
                  `<input type="time" data-hora-id="${s.id}" value="${esc(s.agenda_hora || "06:00")}" ${s.agendada ? "" : "disabled"} aria-label="Horário da agenda de ${esc(s.sigla)}">`
                : '<span class="muted">—</span>'
            }</td>` +
            `<td class="c nowrap"><span class="badge ${s.is_ativa ? "COMPLETED" : "CANCELLED"}">${s.is_ativa ? "Ativa" : "Inativa"}</span></td>` +
            `<td class="nowrap"><button type="button" class="mini fantasma" data-toggle-id="${s.id}" data-ativa="${s.is_ativa}">${
              s.is_ativa ? "desativar" : "reativar"
            }</button>${
              s.tipo === "crawl" || s.tipo === "coleta" ? ` <button type="button" class="mini icone perigo" data-del-id="${s.id}" data-sigla="${esc(s.sigla)}" title="Excluir fonte e histórico (os arquivos baixados ficam)" aria-label="Excluir ${esc(s.sigla)}">${ico("lixo")}</button>` : ""
            }</td></tr>`
        )
        .join("")
    : '<tr><td colspan="8" class="empty">nenhuma fonte cadastrada</td></tr>';
  const sel = $("f-sec");
  const cur = sel.value;
  sel.innerHTML =
    '<option value="">Todas secretarias</option>' +
    secretariasCache.map((s) => `<option value="${esc(s.id)}">${esc(s.sigla)}</option>`).join("");
  sel.value = cur;
  secsLoaded = true;
}

// agenda diária: caixa liga/desliga, campo de hora muda o horário
$("secs-tbody").addEventListener("change", async (e) => {
  const t = e.target;
  const id = t.dataset.agendaId || t.dataset.horaId;
  if (!id) return;
  const hora = document.querySelector(`input[data-hora-id="${id}"]`);
  const patch = (body) =>
    api(`/secretarias/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  try {
    if (t.dataset.agendaId) {
      await patch(t.checked ? { agendada: true, agenda_hora: hora.value || "06:00" } : { agendada: false });
      hora.disabled = !t.checked;
      toast(t.checked ? `Agendada: todo dia às ${hora.value || "06:00"}` : "Agenda desligada");
    } else {
      if (!t.value) return;
      await patch({ agenda_hora: t.value });
      toast(`Horário alterado: todo dia às ${t.value}`);
    }
    loadSecretarias();
  } catch (err) {
    toast(err.message, true);
    loadSecretarias();
  }
});

$("secs-tbody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button");
  if (!btn) return;
  try {
    if (btn.dataset.toggleId) {
      await api(`/secretarias/${btn.dataset.toggleId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ is_ativa: btn.dataset.ativa !== "true" }),
      });
      toast("Secretaria atualizada");
      loadSecretarias();
    } else if (btn.dataset.coletaId) {
      editarColeta(btn.dataset.coletaId);
    } else if (btn.dataset.urlId) {
      const v = await perguntar({ titulo: "Nova URL base", valor: btn.dataset.url });
      if (v === null || !v.trim() || v.trim() === btn.dataset.url) return;
      await api(`/secretarias/${btn.dataset.urlId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url_base: v.trim() }),
      });
      toast("URL atualizada");
      loadSecretarias();
    } else if (btn.dataset.filtroId) {
      const atual = btn.dataset.filtroNull === "true" ? "" : (btn.dataset.filtro === "" ? "*" : btn.dataset.filtro);
      const v = await perguntar({
        titulo: "Quais PDFs baixar?",
        texto: "• vazio = padrão do sistema (só financeiros: editais, contratos…)\n• * = todos os PDFs do site\n• ou uma regex, ex.: remunera|inativ",
        valor: atual,
      });
      if (v === null) return;
      await api(`/secretarias/${btn.dataset.filtroId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pdf_filtro: v.trim() === "" ? null : v.trim() }),
      });
      toast("Filtro atualizado — vale a partir da próxima tarefa");
      loadSecretarias();
    } else if (btn.dataset.delId) {
      if (!(await confirmar({
        titulo: `Excluir ${btn.dataset.sigla}?`,
        texto: "Remove a fonte e o histórico dela do painel. Os arquivos já baixados NÃO são apagados.",
        sim: "Excluir", perigo: true,
      }))) return;
      const r = await api(`/secretarias/${btn.dataset.delId}`, { method: "DELETE" });
      toast(`${r.excluida} excluída (${r.documentos_removidos} registros removidos)`);
      loadSecretarias(); loadJobs(); loadDocuments();
    } else if (btn.dataset.depthId) {
      const cur = btn.dataset.depth;
      const v = await perguntar({
        titulo: "Profundidade",
        texto: "Quantos cliques o robô anda a partir da URL cadastrada até achar os PDFs.\n• 0 = só a própria página\n• 1 = ela e as páginas que ela linka\n• 2, 3… = mais níveis (mais lento)\n• vazio = padrão do sistema",
        valor: cur,
      });
      if (v === null) return;
      const n = v.trim() === "" ? null : parseInt(v, 10);
      if (n !== null && (isNaN(n) || n < 0 || n > 10))
        return toast("Valor inválido — use 0 a 10 ou deixe vazio", true);
      await api(`/secretarias/${btn.dataset.depthId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ max_depth: n }),
      });
      toast("Profundidade atualizada");
      loadSecretarias();
    }
  } catch (err) {
    toast(err.message, true);
  }
});

$("sec-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const depth = parseInt($("sec-depth").value, 10);
    const sec = await api("/secretarias", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        sigla: $("sec-sigla").value,
        url_base: $("sec-url").value,
        max_depth: Number.isNaN(depth) ? null : depth,
        pdf_filtro: $("sec-filtro").value.trim() === "" ? null : $("sec-filtro").value.trim(),
      }),
    });
    toast("Fonte cadastrada");
    if ($("sec-run").checked) {
      const r = await api("/jobs/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ secretarias: [sec.sigla], force_full_scrape: false, max_depth: null }),
      });
      toast(`${r.job_ids.length} tarefa(s) iniciada(s) para ${sec.sigla}`);
      loadJobs();
      loadOverview();
    }
    $("sec-sigla").value = $("sec-url").value = $("sec-depth").value = $("sec-filtro").value = "";
    $("sec-run").checked = false;
    loadSecretarias();
  } catch (err) {
    toast(err.message, true);
  }
});

// ---------- Fonte de dados genérica ----------

let colEditandoId = null;

function colConfig() {
  const modo = $("col-modo").value;
  return {
    url: $("col-url").value.trim(),
    modo,
    caminho: $("col-caminho").value.trim(),
    max_paginas: parseInt($("col-max").value, 10) || 1,
    pagina_inicial: Number.isNaN(parseInt($("col-ini").value, 10)) ? 1 : parseInt($("col-ini").value, 10),
    renderizar: modo === "tabela_html" && $("col-render").checked,
    cabecalhos: $("col-cab").value.trim(),
    passo: parseInt($("col-passo").value, 10) || 0,
    corpo: $("col-corpo").value.trim(),
    variaveis: $("col-variaveis").value.trim(),
    filtro: $("col-filtro").value.trim(),
    linha_cabecalho: modo === "planilha" ? parseInt($("col-cabecalho-linha").value, 10) || 1 : 1,
  };
}

const COL_CAMINHO = {
  json: "ex.: dados.itens · vazio = acha sozinho",
  arquivos: "ex.: dados.itens · vazio = acha sozinho",
  tabela_html: "seletor CSS da tabela, ex.: table.lista · vazio = a maior tabela da página",
  planilha: "aba da planilha ou arquivo dentro do .zip, ex.: Resultados · IFDM* = todas que começam assim",
  arquivo: "não se aplica: o arquivo é guardado como veio",
};

function colAjustaModo() {
  const modo = $("col-modo").value;
  $("col-render-label").hidden = modo !== "tabela_html";
  $("col-cabecalho-label").hidden = modo !== "planilha";
  $("col-caminho").placeholder = COL_CAMINHO[modo] || COL_CAMINHO.json;
  $("col-caminho").disabled = modo === "arquivo";
}
$("col-modo").addEventListener("change", colAjustaModo);
colAjustaModo();

// Preenche o formulario com uma configuracao (fonte em edicao ou base do catalogo)
function colPreenche(c) {
  $("col-modo").value = c.modo;
  $("col-url").value = c.url;
  $("col-caminho").value = c.caminho || "";
  $("col-max").value = c.max_paginas ?? 1;
  $("col-ini").value = c.pagina_inicial ?? 1;
  $("col-render").checked = !!c.renderizar;
  $("col-cab").value = c.cabecalhos || "";
  $("col-passo").value = c.passo || 0;
  $("col-corpo").value = c.corpo || "";
  $("col-variaveis").value = c.variaveis || "";
  $("col-filtro").value = c.filtro || "";
  $("col-cabecalho-linha").value = c.linha_cabecalho || 1;
  // o que esta preenchido no "avancado" nao pode ficar escondido
  $("col-avancado").open = !!(c.cabecalhos || c.corpo || c.variaveis || c.filtro);
  colAjustaModo();
}

function colLimpa() {
  colEditandoId = null;
  $("col-form").reset();
  $("col-sigla").disabled = false;
  $("col-cancelar-edicao").hidden = true;
  $("col-estado").textContent = "";
  $("col-preview").innerHTML = "";
  $("col-catalogo-info").hidden = true;
  $("col-avancado").open = false;
  colDoCatalogo = false;
  colSiglaDoCatalogo = "";
  colAjustaModo();
}
$("col-cancelar-edicao").addEventListener("click", colLimpa);

// ---------- bases prontas (catalogo) ----------

let colCatalogo = [];
let colDoCatalogo = false; // o formulario mostra a receita de uma base, sem edicao de quem usa
let colSiglaDoCatalogo = ""; // sigla que o catalogo pos (trocar de base troca a sigla; a digitada fica)
$("col-form").addEventListener("input", (e) => {
  if (e.target.id !== "col-catalogo") colDoCatalogo = false;
});
const COL_SITUACAO = {
  automatica: "Coleta automática",
  pesada: "Automática, com arquivo grande — leia a observação",
  manual: "Sem via automática (o motivo e como obter)",
};

async function colCarregaCatalogo() {
  try {
    colCatalogo = await api("/coletas/catalogo");
    avisa("bases", colCatalogo);
  } catch (err) {
    return; // sem catalogo o formulario segue funcionando
  }
  const sel = $("col-catalogo");
  for (const [situacao, titulo] of Object.entries(COL_SITUACAO)) {
    const grupo = document.createElement("optgroup");
    grupo.label = titulo;
    for (const b of colCatalogo.filter((x) => x.situacao === situacao)) {
      const o = document.createElement("option");
      o.value = b.id;
      o.textContent = b.nome;
      grupo.appendChild(o);
    }
    if (grupo.children.length) sel.appendChild(grupo);
  }
}

$("col-catalogo").addEventListener("change", () => {
  const b = colCatalogo.find((x) => x.id === $("col-catalogo").value);
  const info = $("col-catalogo-info");
  info.hidden = !b;
  if (!b) return;
  const fonte = `<b>${esc(b.nome)}</b><span class="catalogo-meta">${esc(b.orgao)} · conferida em ${esc(b.conferido_em)}</span>`;
  info.className = "callout catalogo-info" + (b.config ? (b.situacao === "pesada" ? " aviso" : " ok") : " aviso");
  if (!b.config) {
    info.innerHTML = `${fonte}<p><b>Sem coleta automática.</b> ${esc(b.motivo)}</p><p><b>Como obter:</b> ${esc(b.como_obter)}</p>`;
    // a receita da base escolhida antes nao pode ficar parecendo a desta
    if (colDoCatalogo && !colEditandoId) {
      const sigla = $("col-sigla").value;
      $("col-form").reset();
      $("col-catalogo").value = b.id;
      if (sigla !== colSiglaDoCatalogo) $("col-sigla").value = sigla;
      $("col-avancado").open = false;
      $("col-preview").innerHTML = "";
      colDoCatalogo = false;
      colSiglaDoCatalogo = "";
      colAjustaModo();
    }
    return;
  }
  info.innerHTML = `${fonte}<p>${esc(b.obs)}</p>`;
  colPreenche(b.config);
  const sigla = $("col-sigla");
  if (!colEditandoId && (!sigla.value.trim() || sigla.value === colSiglaDoCatalogo)) {
    sigla.value = b.sigla || "";
    colSiglaDoCatalogo = sigla.value;
  }
  colDoCatalogo = true;
  $("col-preview").innerHTML = "";
});
colCarregaCatalogo();

function editarColeta(id) {
  const s = secretariasCache.find((x) => x.id === id);
  if (!s || !s.coleta) return;
  const c = s.coleta;
  colEditandoId = id;
  $("col-sigla").value = s.sigla;
  $("col-sigla").disabled = true;
  $("col-catalogo").value = "";
  $("col-catalogo-info").hidden = true;
  colPreenche(c);
  $("col-cancelar-edicao").hidden = false;
  $("col-estado").textContent = `editando ${s.sigla}`;
  irPara("coletar");
  $("col-form").scrollIntoView({ behavior: "smooth", block: "center" });
}

$("col-testar").addEventListener("click", async () => {
  if (!$("col-url").value.trim()) return toast("Informe a URL", true);
  $("col-testar").disabled = true;
  $("col-preview").innerHTML = '<p class="callout carregando">buscando a primeira página…</p>' +
    '<div class="prev-wrap" aria-hidden="true"><i class="ossos ossos-previa"></i></div>';
  try {
    // editando: os cabecalhos chegam mascarados; a API usa os valores guardados da fonte
    const r = await api("/coletas/testar" + (colEditandoId ? `?fonte=${encodeURIComponent(colEditandoId)}` : ""), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(colConfig()),
    });
    const avisos = (r.avisos || []).map((a) => `<p class="callout aviso">${esc(a)}</p>`).join("");
    if (!r.total_na_pagina) {
      $("col-preview").innerHTML = avisos + (colConfig().filtro
        ? '<p class="callout aviso">O site respondeu, mas nenhuma linha passou pelo filtro. Confira o filtro (ou teste sem ele para ver as colunas).</p>'
        : '<p class="callout aviso">O site respondeu, mas não encontrei nenhum registro. Ajuste o campo “onde estão os dados”.</p>');
    } else {
      // varias combinacoes de variaveis: a previa mostra so a primeira
      const combos = r.combinacoes > 1 ? ` — do 1º de ${r.combinacoes} pedidos (um por combinação das variáveis)` : "";
      const total = `${r.total_na_pagina}${r.parcial ? "+" : ""}`;
      const parcial = r.parcial ? " A prévia leu só o começo do arquivo; a coleta lê tudo." : "";
      const oque = colConfig().modo === "arquivo" ? "arquivo(s) a guardar" : "registro(s) na 1ª página";
      $("col-preview").innerHTML = avisos +
        `<p class="callout ok">${total} ${oque}${combos}, ${r.colunas.length} coluna(s).${parcial} Prévia:</p>` +
        `<div class="prev-wrap"><table><thead><tr>${r.colunas.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>` +
        r.linhas.map((l) => `<tr>${r.colunas.map((c) => `<td title="${esc(l[c])}">${esc(l[c])}</td>`).join("")}</tr>`).join("") +
        "</tbody></table></div>";
      olhaFaixa($("col-preview").querySelector(".prev-wrap"), "Prévia dos dados");
    }
  } catch (err) {
    $("col-preview").textContent = "";
    toast(err.message, true);
  } finally {
    $("col-testar").disabled = false;
  }
});

$("col-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("col-salvar").disabled = true;
  try {
    const cfg = colConfig();
    let sec;
    if (colEditandoId) {
      sec = await api(`/coletas/${colEditandoId}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(cfg),
      });
      toast("Fonte atualizada");
    } else {
      sec = await api("/coletas", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...cfg, sigla: $("col-sigla").value }),
      });
      toast("Fonte cadastrada");
    }
    if ($("col-run").checked) {
      const r = await api("/jobs/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ secretarias: [sec.sigla], force_full_scrape: false, max_depth: null }),
      });
      toast(`Coleta de ${sec.sigla} iniciada`);
      loadJobs(); loadOverview();
    }
    colLimpa();
    loadSecretarias();
  } catch (err) {
    toast(err.message, true);
  } finally {
    $("col-salvar").disabled = false;
  }
});

// ---------- Jobs ----------

let jobsDados = [];
async function loadJobs() {
  jobsDados = await api("/jobs?limit=60");
  desenhaJobs();
  desenhaRitmo();
}

// Ultimas tarefas em barras, da mais antiga para a mais nova. A altura usa a raiz quadrada: uma tarefa
// de milhares de arquivos nao achata as outras. Os mesmos numeros estao na tabela "Tarefas recentes".
let ritmoLista = [];
function desenhaRitmo() {
  ritmoLista = jobsDados.slice(0, 36).reverse();
  const maior = Math.max(4, ...ritmoLista.map((j) => j.pdfs_baixados_sucesso)); // tarefas de 1 arquivo nao viram barra cheia
  const cor = (j) => (j.status === "RUNNING" ? "andando" : j.status === "FAILED" || j.pdfs_falhas > 0 ? "falha" : j.pdfs_baixados_sucesso ? "" : "nada");
  const quantas = (c) => ritmoLista.filter((j) => cor(j) === c).length;
  const dica = $("ritmo").querySelector(".ritmo-dica") || Object.assign(document.createElement("span"), { className: "ritmo-dica vidro" });
  $("ritmo").innerHTML = ritmoLista.map((j, i) => `<i class="${cor(j)}" style="--a:${Math.sqrt(j.pdfs_baixados_sucesso / maior).toFixed(3)};--i:${i}"></i>`).join("");
  $("ritmo").appendChild(dica);
  $("ritmo-legenda").textContent = ritmoLista.length
    ? `${ritmoLista.length === 1 ? "Última tarefa" : `Últimas ${ritmoLista.length} tarefas`}: quanto mais alta a barra, mais arquivos`
    : "Cada tarefa vira uma barra aqui: quanto mais alta, mais arquivos";
  $("ritmo-cores").innerHTML = quantas("falha") || quantas("andando")
    ? [["ok", "", "sem falha"], ["ruim", "falha", "com falha"], ["sem", "andando", "em andamento"]].filter(([, c]) => quantas(c)).map(([leg, c, nome]) => `<span class="${leg}"><b>${quantas(c)}</b> ${nome}</span>`).join("")
    : "";
  $("ritmo-resumo").textContent = `${ritmoLista.reduce((t, j) => t + j.pdfs_baixados_sucesso, 0)} arquivos baixados por elas; os números de cada uma estão em “Tarefas recentes”.`;
}
$("ritmo").addEventListener("pointermove", (e) => {
  const barra = e.target.closest("i");
  const j = barra && ritmoLista[[...barra.parentElement.children].indexOf(barra)];
  const dica = $("ritmo").querySelector(".ritmo-dica");
  if (!j) return;
  dica.textContent = "";
  dica.append(Object.assign(document.createElement("b"), { textContent: j.secretaria }),
    `${num(j.pdfs_baixados_sucesso)} arquivo(s)${j.pdfs_falhas ? `, ${num(j.pdfs_falhas)} falha(s)` : ""}, ${fmtHora(j.started_at)}`);
  const sobra = $("ritmo").offsetWidth - dica.offsetWidth; // nao passa da borda direita
  dica.style.transform = `translate3d(${Math.round(Math.min(sobra, Math.max(0, barra.offsetLeft + barra.offsetWidth / 2 - dica.offsetWidth / 2)))}px, 0, 0)`;
  dica.classList.add("visivel");
});
$("ritmo").addEventListener("pointerleave", () => $("ritmo").querySelector(".ritmo-dica")?.classList.remove("visivel"));

function desenhaJobs() {
  const jobs = jobsDados;
  $("jobs-tbody").innerHTML = jobs.length
    ? fatia("jobs", jobs, 10, $("jobs-tbody").closest(".tabela-rolavel"), desenhaJobs)
        .map(
          (j) =>
            `<tr><td class="mono" title="${j.job_id}">${j.job_id.slice(0, 8)}…</td>` +
            `<td class="nowrap">${esc(j.secretaria)}</td><td class="nowrap">${badge(j.status)}</td>` +
            `<td>${j.pdfs_descobertos > 0 ? barra(Math.min(100, Math.round(((j.pdfs_baixados_sucesso + j.pdfs_falhas + (j.sem_dados || 0)) * 100) / j.pdfs_descobertos)), j.status === "COMPLETED", j.status === "COMPLETED" && j.pdfs_baixados_sucesso === 0, j.status === "RUNNING") : "–"}</td>` +
            `<td>${j.pdfs_descobertos}</td><td class="${j.pdfs_baixados_sucesso ? "n-ok" : "n-zero"}">${j.pdfs_baixados_sucesso}</td>` +
            `<td class="${j.pdfs_falhas ? "n-ruim" : "n-zero"}">${j.pdfs_falhas}</td><td class="mono">${fmtDate(j.started_at)}</td>` +
            `<td class="nowrap">${
              j.status === "RUNNING"
                ? `<button type="button" class="mini perigo" data-cancel="${j.job_id}" title="Interrompe a tarefa (o que já foi baixado fica)">cancelar</button> `
                : ""
            }${
              j.pdfs_baixados_sucesso > 0
                ? `<a class="mini" href="${API}/jobs/${j.job_id}/download" title="Baixa todos os arquivos desta tarefa em um .zip">${ico("baixar")}zip</a>`
                : ""
            }</td></tr>`
        )
        .join("")
    : '<tr><td colspan="9" class="empty">nenhuma tarefa ainda</td></tr>';
}

$("jobs-tbody").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-cancel]");
  if (!b) return;
  if (!(await confirmaCancelar())) return;
  b.disabled = true;
  try {
    const r = await api(`/jobs/${b.dataset.cancel}/cancel`, { method: "POST" });
    toast(`Tarefa cancelada (${r.pendentes_removidos} pendente(s) descartado(s))`);
    loadJobs(); loadOverview(); loadProgressoTarefas();
  } catch (err) {
    toast(err.message, true);
    b.disabled = false;
  }
});

$("btn-start").addEventListener("click", async () => {
  const selecionadas = [...document.querySelectorAll("#secretaria-checks input:checked")].map(
    (c) => c.value
  );
  if (!selecionadas.length) return toast("Selecione ao menos uma secretaria", true);
  $("btn-start").disabled = true;
  try {
    const r = await api("/jobs/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        secretarias: selecionadas,
        ...(selecionadas.includes("IOEPA")
          ? { ano_ini: parseInt($("ano-ini").value, 10), ano_fim: parseInt($("ano-fim").value, 10) }
          : {}),
        force_full_scrape: $("force").checked,
        max_depth: Number.isNaN(parseInt($("max-depth").value, 10))
          ? null
          : parseInt($("max-depth").value, 10),
      }),
    });
    $("start-result").textContent = "tarefas: " + r.job_ids.join(", ");
    toast(`${r.job_ids.length} tarefa(s) iniciada(s)`);
    loadJobs();
    loadOverview();
  } catch (err) {
    toast(err.message, true);
  } finally {
    $("btn-start").disabled = false;
  }
});

// ---------- Dados abertos (transparência) ----------

// Lista de órgãos: SEMPRE a lista completa (base = despesas). O que o dataset
// escolhido não tem aparece em cinza e não dá para marcar; o que só ele tem
// (ex.: convênios) entra no fim. O valor enviado é a chave do próprio dataset.
const normOrg = (t) =>
  (t || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toUpperCase().replace(/[^A-Z0-9]/g, "");

function montaOrgaos(base, doDataset) {
  const marcados = new Set(
    [...document.querySelectorAll("#folha-orgaos-checks input:checked")].map((c) => c.dataset.chave)
  );
  const item = (valor, rotulo, titulo, disponivel, marcado) =>
    `<label class="${disponivel ? "" : "indisp"}" title="${esc(titulo)}">` +
    `<input type="checkbox" data-chave="${esc(rotulo)}" value="${esc(valor)}" ` +
    `${disponivel ? "" : 'disabled data-indisp="1"'} ${marcado ? "checked" : ""}> ${esc(rotulo)}</label>`;
  const usados = new Set();
  // a lista base escreve "Nome do órgão-SIGLA": compara também sem o final "-SIGLA"
  const nomeSemSigla = (m) => {
    const nome = normOrg(m.orgao), sg = normOrg(m.sigla);
    return sg && nome.endsWith(sg) ? nome.slice(0, -sg.length) : nome;
  };
  const indiceDe = (m) =>
    doDataset.findIndex((e, i) =>
      !usados.has(i) &&
      [e.sigla, e.orgao].some(
        (v) =>
          normOrg(v) &&
          (normOrg(v) === normOrg(m.sigla) || normOrg(v) === normOrg(m.orgao) || normOrg(v) === nomeSemSigla(m))
      )
    );
  const linhas = base.map((m) => {
    const i = indiceDe(m);
    if (i < 0) return item("", m.sigla, `${m.orgao} — sem dados neste dataset`, false, false);
    usados.add(i);
    const e = doDataset[i];
    return item(e.sigla, m.sigla, e.orgao || m.orgao, true, marcados.has(m.sigla));
  });
  doDataset.forEach((e, i) => {
    if (!usados.has(i)) linhas.push(item(e.sigla, e.sigla, e.orgao, true, marcados.has(e.sigla)));
  });
  return linhas.join("");
}

// periodo escolhido pela pessoa (de/até) — sobrevive a troca de dataset e às recargas
const periodoEscolhido = { de: null, ate: null };
$("folha-de").addEventListener("change", () => { periodoEscolhido.de = $("folha-de").value; });
$("folha-ate").addEventListener("change", () => { periodoEscolhido.ate = $("folha-ate").value; });

// Reaplica o valor escolhido; se o dataset novo for anual (sem o mes), usa o
// mesmo ano: o primeiro mes/ano para "de", o ultimo para "até"
function restauraPeriodo(sel, valor, qual) {
  if (!valor) return;
  const ops = [...sel.options].map((o) => o.value);
  if (ops.includes(valor)) { sel.value = valor; return; }
  const ano = valor.split("-")[0];
  const doAno = ops.filter((v) => v.split("-")[0] === ano);
  if (doAno.length) sel.value = qual === "primeiro" ? doAno[0] : doAno[doAno.length - 1];
}

const rotuloPeriodo = (v) => {
  const [a, m] = (v || "").split("-");
  return m ? `${a}-${m.padStart(2, "0")}` : a;
};

// Texto da confirmacao: mostra exatamente o que vai ser pedido (o titulo da janela diz a acao)
function resumoColeta(orgaos) {
  const ds = $("folha-dataset");
  const semPeriodo = $("folha-de").disabled;
  const per = semPeriodo ? "sem período (inventário atual)"
    : `${rotuloPeriodo($("folha-de").value)} até ${rotuloPeriodo($("folha-ate").value)}`;
  const orgs = orgaos ? `${orgaos.length} órgão(s): ${orgaos.slice(0, 8).join(", ")}${orgaos.length > 8 ? "…" : ""}` : "todos os órgãos";
  return `• Dataset: ${ds.options[ds.selectedIndex].text}\n• Período: ${per}\n• Órgãos: ${orgs}` +
    `${$("folha-force").checked ? "\n• Recoletar: sim (consulta tudo de novo)" : ""}`;
}

async function loadFolhaOpcoes() {
  try {
    const ds = $("folha-dataset").value;
    // "*" (todos os datasets): usa as opcoes da folha so como referencia
    // de periodo/orgaos — cada dataset resolve os proprios no backend
    const o = await api(`/transparencia/opcoes?dataset=${ds === "*" ? "despesas" : ds}`);
    const snapshot = o.periodos.length === 0;
    const opts = o.periodos
      .map((p) => {
        const mes = p.mes ?? 1;
        const rotulo = p.mes ? `${p.ano}-${String(mes).padStart(2, "0")}` : `${p.ano}`;
        return `<option value="${esc(p.ano)}-${esc(mes)}">${esc(rotulo)}</option>`;
      })
      .join("");
    $("folha-de").innerHTML = snapshot ? '<option value="2025-1">—</option>' : opts;
    $("folha-ate").innerHTML = snapshot ? '<option value="2025-1">—</option>' : opts;
    $("folha-de").disabled = $("folha-ate").disabled = snapshot;
    if (o.periodos.length) {
      // default: ano corrente inteiro (ou o que houver)
      const ini = o.periodos.findIndex((p) => p.ano === o.periodos[o.periodos.length - 1].ano);
      $("folha-de").selectedIndex = Math.max(0, ini);
      $("folha-ate").selectedIndex = o.periodos.length - 1;
      // ...mas o periodo que VOCE escolheu tem prioridade: antes, trocar o dataset
      // (ou a recarga automatica) voltava tudo para o ano corrente sem avisar
      restauraPeriodo($("folha-de"), periodoEscolhido.de, "primeiro");
      restauraPeriodo($("folha-ate"), periodoEscolhido.ate, "ultimo");
    }
    const ehUG = ds.endsWith("_ug") || ds.startsWith("tjpa_") || ds.startsWith("dpepa_") || ds.startsWith("alepa_") || ds.startsWith("tcm_") || ds.startsWith("mppa_") || ds.startsWith("sigplan_"); // lista propria de unidades gestoras (sem a base de órgãos)
    let base = ehUG ? [] : o.orgaos;
    if (!ehUG && ds !== "*" && ds !== "despesas") {
      try {
        base = (await api("/transparencia/opcoes?dataset=despesas")).orgaos;
      } catch (e) {
        base = o.orgaos; // sem a lista base: mostra só os do dataset
      }
    }
    // "todos os datasets": entram também os órgãos dos outros poderes (ALEPA,
    // MPPA, TCM-PA, DPE-PA, TJPA...) — marcar um deles põe na fila só os datasets dele
    let doDataset = o.orgaos;
    if (ds === "*") {
      try {
        const extras = await api("/transparencia/orgaos-extras");
        base = [...base, ...extras];
        doDataset = [...doDataset, ...extras];
      } catch (e) {
        /* sem a lista extra: segue só com o Executivo */
      }
    }
    // Diário Oficial (IOEPA) fica sempre na lista; só é marcável no dataset dele
    if (!ehUG && !base.some((g) => g.sigla === "IOEPA")) {
      base = [...base, { sigla: "IOEPA", orgao: "Imprensa Oficial do Estado — Diário Oficial" }];
    }
    $("folha-orgaos-checks").innerHTML =
      base.length || doDataset.length ? montaOrgaos(base, doDataset) : '<span class="empty">sem órgãos</span>';
    // reaplica o estado atual de "todos" (a lista acaba de ser recriada)
    const todosOn = $("folha-todos").checked;
    document.querySelectorAll("#folha-orgaos-checks input").forEach((c) => {
      c.disabled = todosOn || c.dataset.indisp === "1";
      if (todosOn) c.checked = false;
    });
    folhaOpcoesLoaded = true;
  } catch (e) {
    $("folha-orgaos-checks").innerHTML = '<span class="empty">falha ao carregar opções</span>';
  }
}

$("folha-dataset").addEventListener("change", loadFolhaOpcoes);

$("folha-todos").addEventListener("change", () => {
  const on = $("folha-todos").checked;
  document.querySelectorAll("#folha-orgaos-checks input").forEach((c) => {
    c.disabled = on || c.dataset.indisp === "1";
    if (on) c.checked = false;
  });
});

$("btn-folha").addEventListener("click", async () => {
  const todos = $("folha-todos").checked;
  const orgaos = todos
    ? null
    : [...document.querySelectorAll("#folha-orgaos-checks input:checked")].map((c) => c.value);
  if (!todos && !orgaos.length) return toast("Selecione ao menos um órgão (ou marque todos)", true);
  const [anoIni, mesIni] = $("folha-de").value.split("-").map(Number);
  const [anoFim, mesFim] = $("folha-ate").value.split("-").map(Number);
  if (!(await confirmar({ titulo: "Coletar agora?", texto: resumoColeta(orgaos), sim: "Coletar" }))) return;
  $("btn-folha").disabled = true;
  try {
    const r = await api("/transparencia/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dataset: $("folha-dataset").value,
        ano_ini: anoIni, mes_ini: mesIni,
        ano_fim: anoFim, mes_fim: mesFim,
        orgaos, force: $("folha-force").checked,
      }),
    });
    if (r.job_ids) {
      $("folha-result").textContent = `${r.job_ids.length} jobs disparados (1 por dataset)`;
      toast(`${r.job_ids.length} coletas disparadas`);
    } else {
      $("folha-result").textContent = "job: " + r.job_id;
      toast("Coleta disparada");
    }
    loadJobs();
    loadOverview();
  } catch (err) {
    toast(err.message, true);
  } finally {
    $("btn-folha").disabled = false;
  }
});

// ---------- Fila automática (uma coleta por vez) ----------

const FILA_ROTULO = {
  AGUARDANDO: ["Na fila", "PENDING"], RODANDO: ["Rodando", "RUNNING"], CONCLUIDA: ["Concluída", "COMPLETED"],
  FALHOU: ["Falhou", "FAILED"], CANCELADA: ["Cancelada", "CANCELLED"],
};

const FILA_POR_PAG = 12;
let filaPag = 0;
let filaItens = [];

async function loadFila() {
  filaItens = await api("/fila");
  $("fila-box").hidden = !filaItens.length;
  desenhaFila();
}

function desenhaFila() {
  const total = filaItens.length;
  const paginas = Math.max(1, Math.ceil(total / FILA_POR_PAG));
  filaPag = Math.min(Math.max(filaPag, 0), paginas - 1);
  $("fila-pag").hidden = total <= FILA_POR_PAG;
  $("fila-pag-info").textContent = `${filaPag * FILA_POR_PAG + 1}–${Math.min(total, (filaPag + 1) * FILA_POR_PAG)} de ${total}`;
  $("fila-ant").disabled = filaPag === 0;
  $("fila-prox").disabled = filaPag >= paginas - 1;
  const ordemDe = new Map();
  let pos = 0;
  filaItens.forEach((i) => { if (i.status === "AGUARDANDO") ordemDe.set(i.id, ++pos); });
  $("fila-tbody").innerHTML = filaItens
    .slice(filaPag * FILA_POR_PAG, (filaPag + 1) * FILA_POR_PAG)
    .map((i) => {
      const [rot, cls] = FILA_ROTULO[i.status] || [i.status, ""];
      const ordem = ordemDe.has(i.id) ? `${ordemDe.get(i.id)}º` : "";
      return `<tr><td class="nowrap">${esc(ordem)}</td><td>${esc(i.nome)}${i.recoletar ? ' <span class="hint">(recoletar)</span>' : ""}</td>` +
        `<td class="nowrap">${esc(i.periodo)}</td><td>${esc(i.orgaos)}</td>` +
        `<td class="nowrap"><span class="badge ${cls}" title="${esc(i.erro || "")}">${esc(rot)}</span></td>` +
        `<td>${i.status === "RODANDO" ? '<span class="hint nowrap">veja o progresso no Painel</span>'
          : `<button type="button" class="mini icone" data-fila-del="${esc(i.id)}" title="Tirar da fila" aria-label="Tirar da fila">${ico("x")}</button>`}</td></tr>`;
    })
    .join("");
}

$("fila-ant").addEventListener("click", () => { filaPag--; desenhaFila(); });
$("fila-prox").addEventListener("click", () => { filaPag++; desenhaFila(); });

$("btn-fila").addEventListener("click", async () => {
  const todos = $("folha-todos").checked;
  const orgaos = todos
    ? null
    : [...document.querySelectorAll("#folha-orgaos-checks input:checked")].map((c) => c.value);
  if (!todos && !orgaos.length) return toast("Selecione ao menos um órgão (ou marque todos)", true);
  const [anoIni, mesIni] = $("folha-de").value.split("-").map(Number);
  const [anoFim, mesFim] = $("folha-ate").value.split("-").map(Number);
  if (!(await confirmar({ titulo: "Pôr na fila (uma por vez)?", texto: resumoColeta(orgaos), sim: "Pôr na fila" }))) return;
  $("btn-fila").disabled = true;
  try {
    const r = await api("/fila", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dataset: $("folha-dataset").value,
        ano_ini: anoIni, mes_ini: mesIni, ano_fim: anoFim, mes_fim: mesFim,
        orgaos, force: $("folha-force").checked,
      }),
    });
    toast(`${r.adicionados} coleta(s) na fila — rodam uma de cada vez, sozinhas`);
    loadFila();
  } catch (err) {
    toast(err.message, true);
  } finally {
    $("btn-fila").disabled = false;
  }
});

$("fila-tbody").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-fila-del]");
  if (!b) return;
  try {
    await api(`/fila/${b.dataset.filaDel}`, { method: "DELETE" });
    loadFila();
  } catch (err) { toast(err.message, true); }
});

$("fila-esvaziar").addEventListener("click", async () => {
  if (!(await confirmar({
    titulo: "Tirar da fila tudo o que ainda não começou?",
    texto: "A coleta que está rodando continua — para ela, use cancelar no progresso.",
    sim: "Esvaziar fila", perigo: true,
  }))) return;
  try {
    const r = await api("/fila/esvaziar", { method: "POST" });
    toast(`${r.removidos} coleta(s) tirada(s) da fila`);
    loadFila();
  } catch (err) { toast(err.message, true); }
});

$("fila-limpar").addEventListener("click", async () => {
  try {
    const r = await api("/fila/limpar", { method: "POST" });
    toast(`${r.removidos} item(ns) removido(s) da lista`);
    loadFila();
  } catch (err) { toast(err.message, true); }
});

// ---------- Documentos ----------

async function loadDocuments() {
  const params = new URLSearchParams({ page: docPage, size: 12 });
  if ($("f-sec").value) params.set("secretaria_id", $("f-sec").value);
  if ($("f-status").value) params.set("status_download", $("f-status").value);
  const d = await api("/documents?" + params);
  docPages = d.pages || 1;
  $("docs-tbody").innerHTML = d.items.length
    ? d.items
        .map(
          (i) =>
            `<tr><td class="url" title="${esc(i.url_origem)}">${esc(i.url_origem)}</td>` +
            `<td class="nowrap">${badge(i.status_download)}</td>` +
            `<td class="c">${i.magic_byte_valido === null ? '<span class="muted">—</span>' : i.magic_byte_valido
              ? `<span class="sim" title="É um PDF de verdade">${ico("check")}<span class="so-leitor">sim</span></span>`
              : `<span class="nao" title="O arquivo não é um PDF">${ico("x")}<span class="so-leitor">não</span></span>`}</td>` +
            `<td class="nowrap">${fmtBytes(i.tamanho_bytes)}</td>` +
            `<td class="mono" title="${esc(i.hash_sha256)}">${i.hash_sha256 ? esc(i.hash_sha256.slice(0, 10)) + "…" : "—"}</td>` +
            `<td class="mono">${
              i.minio_path
                ? `<a class="mini icone" href="${API}/documents/${esc(i.id)}/file?download=true" title="Baixar arquivo" aria-label="Baixar arquivo">${ico("baixar")}</a> <a href="${API}/documents/${esc(i.id)}/file" target="_blank" rel="noopener" title="${esc(i.minio_path)}">${esc(i.minio_path)}</a>`
                : "—"
            }</td>` +
            `<td class="mono" title="encontrado em ${fmtDate(i.created_at)}">${fmtDate(i.downloaded_at || i.created_at)}</td></tr>`
        )
        .join("")
    : '<tr><td colspan="7" class="empty">sem documentos</td></tr>';
  $("pg-info").textContent = `pág. ${d.page}/${d.pages} · ${d.total} docs`;
  $("pg-prev").disabled = docPage <= 1;
  $("pg-next").disabled = docPage >= docPages;
}

$("pg-prev").addEventListener("click", () => { if (docPage > 1) { docPage--; loadDocuments(); } });
$("pg-next").addEventListener("click", () => { if (docPage < docPages) { docPage++; loadDocuments(); } });
$("f-sec").addEventListener("change", () => { docPage = 1; loadDocuments(); });
$("f-status").addEventListener("change", () => { docPage = 1; loadDocuments(); });

// ---------- Loop ----------

const fmtHora = (iso) =>
  iso
    ? new Date(iso).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })
    : "";

// tarefas terminadas ficam na lista até você dispensar (guardado neste navegador)
function tarefasDispensadas() {
  try {
    return new Set(JSON.parse(localStorage.getItem("tarefasDispensadas") || "[]"));
  } catch (e) {
    return new Set();
  }
}

function dispensarTarefa(id) {
  const d = tarefasDispensadas();
  d.add(id);
  try {
    localStorage.setItem("tarefasDispensadas", JSON.stringify([...d].slice(-200)));
  } catch (e) {}
}

let progRedesenha = () => {};
async function loadProgressoTarefas() {
  try {
    const p = await api("/progresso/tarefas");
    const dispensadas = tarefasDispensadas();
    const tarefas = p.tarefas.filter((t) => t.situacao === "RUNNING" || !dispensadas.has(t.job_id));
    if (!tarefas.length) { $("prog-tarefas").hidden = true; return; }
    $("prog-tarefas").hidden = false;
    const g = p.geral;
    $("prog-geral").hidden = g.tarefas_rodando < 2;
    if (g.tarefas_rodando >= 2) {
      const pg = g.percentual ?? 0;
      $("prog-geral-txt").textContent = `Geral: ${g.tarefas_rodando} tarefas rodando — ${g.concluidos} de ${g.total} itens`;
      $("prog-geral-bar").style.setProperty("--p", fracao(pg));
      $("prog-geral-pct").textContent = pg + "%";
    }
    progRedesenha = () => {
    $("prog-tarefas-lista").innerHTML = fatia("prog", tarefas, 10, $("prog-tarefas-lista"), progRedesenha)
      .map((t) => {
        const feito = t.situacao === "COMPLETED";
        const falhou = t.situacao === "FAILED";
        const vazio = feito && t.baixados === 0 && !t.ja_existiam;  // concluida sem baixar nem achar nada guardado
        const falhas = (t.falhas ? ` · ${t.falhas} falha(s)` : "") + (t.sem_dados ? ` · ${t.sem_dados} sem dados` : "");
        const quando = fmtHora(t.concluida_em);
        // o desfecho vira icone + cor (classe ok/ruim na frase), no lugar dos sinais de texto
        const desfecho = feito ? (vazio ? "ruim" : "ok") : falhou ? "ruim" : "";
        const texto = feito
          ? vazio
            ? `Concluída, mas nenhum arquivo foi baixado${quando ? " em " + quando : ""} — ${t.texto}${falhas}`
            : `Download concluído${quando ? " em " + quando : ""} — ${t.texto}${falhas}`
          : falhou
            ? `Interrompida${quando ? " em " + quando : ""} — ${t.texto}${falhas}`
            : `${t.texto}${falhas}`;
        const fechar = t.situacao === "RUNNING"
          ? `<button type="button" class="mini perigo" data-cancel="${esc(t.job_id)}" title="Interrompe a tarefa">cancelar</button>`
          : `<button type="button" class="mini icone" data-dispensar="${esc(t.job_id)}" title="Remover da lista" aria-label="Remover da lista">${ico("x")}</button>`;
        const pct = feito && t.percentual == null ? 100 : t.percentual;
        return `<div class="prog-item"><div class="prog-resumo"><span><b>${esc(t.fonte)}</b> <span class="hint">${esc(t.descricao)}</span></span>` +
          `<span class="prog-acoes">${badge(t.situacao)} ${fechar}</span></div>` +
          `${pct == null ? "" : barra(Number(pct) || 0, feito, vazio, t.situacao === "RUNNING")}` +
          `${chips(t.baixados, t.falhas || 0, t.sem_dados || 0, t.total, t.ja_existiam || 0)}` +
          `<div class="hint ${desfecho}">${desfecho ? ico(desfecho === "ok" ? "check" : "x") : ""}${esc(texto)}</div></div>`;
      })
      .join("");
    };
    progRedesenha();
  } catch (err) {
    $("prog-tarefas").hidden = true;
  }
}

$("prog-tarefas-lista").addEventListener("click", async (e) => {
  const c = e.target.closest("button[data-cancel]");
  if (c) {
    if (!(await confirmaCancelar())) return;
    try {
      const r = await api(`/jobs/${c.dataset.cancel}/cancel`, { method: "POST" });
      toast(`Tarefa cancelada (${r.pendentes_removidos} pendente(s) descartado(s))`);
      loadJobs(); loadOverview(); loadProgressoTarefas();
    } catch (err) { toast(err.message, true); }
    return;
  }
  const b = e.target.closest("button[data-dispensar]");
  if (!b) return;
  dispensarTarefa(b.dataset.dispensar);
  loadProgressoTarefas();
});

// A API nao respondeu: onde ainda esta escrito "carregando" entra um aviso.
// O que ja estava desenhado fica como esta (uma falha passageira nao apaga a tabela).
function semResposta(idTbody, colunas) {
  const tb = $(idTbody);
  if (tb.querySelector(".ossos"))
    tb.innerHTML = `<tr><td colspan="${colunas}" class="empty erro">sem resposta da API</td></tr>`;
}
const semSecretarias = () => {
  semResposta("secs-tbody", 8);
  if ($("secretaria-checks").querySelector(".osso")) $("secretaria-checks").innerHTML = '<span class="empty">sem resposta da API</span>';
};

function refreshAll() {
  loadOverview();
  loadProgressoTarefas();
  loadJobs().catch(() => semResposta("jobs-tbody", 9));
  loadDocuments().catch(() => semResposta("docs-tbody", 7));
  loadFila().catch(() => {});
  loadDrive();
  // self-healing: o que falhar no boot (API ainda subindo) retenta aqui
  // ate conseguir uma vez — depois nao re-entra p/ nao apagar a selecao
  if (!secsLoaded) loadSecretarias().catch(semSecretarias);
  if (!folhaOpcoesLoaded) loadFolhaOpcoes();
}

loadSecretarias().catch(semSecretarias).then(refreshAll);
loadFolhaOpcoes();
// aba em segundo plano nao consulta (cada aba aberta multiplicava a carga);
// ao voltar para a aba, atualiza na hora
setInterval(() => { if ($("autorefresh").checked && !document.hidden) refreshAll(); }, 5000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && $("autorefresh").checked) refreshAll();
});

// Frase de estado no topo de um painel (.callout). tom: "" (informativo) | ok | aviso | erro
function poeEstado(id, texto, tom = "") {
  $(id).textContent = texto;
  $(id).className = "callout" + (tom ? " " + tom : "");
}

// ---------- Atualização automática dos dados abertos ----------
// A lista vem em grupos, pelo prefixo do nome interno do dado (sem prefixo = primeiro grupo),
// na ordem em que a API manda
const AUTO_GRUPOS = [
  ["tjpa_", "TJPA — Tribunal de Justiça"], ["dpepa_", "DPE-PA — Defensoria Pública"],
  ["alepa_", "ALEPA — Assembleia Legislativa"], ["tcm_", "TCM-PA — Tribunal de Contas dos Municípios"],
  ["mppa_", "MPPA — Ministério Público"], ["sigplan_", "SIGPLAN"],
];
const AUTO_GRUPO_GERAL = "Portal da Transparência do Estado e Diário Oficial";
const autoGrupoDe = (slug) => (AUTO_GRUPOS.find(([prefixo]) => slug.startsWith(prefixo)) || [null, AUTO_GRUPO_GERAL])[1];

// carrega UMA vez (nao em refreshAll: apagaria as marcacoes em andamento)
async function loadAuto() {
  try {
    const c = await api("/dados-automaticos");
    avisa("auto", c);
    $("auto-freq").value = c.frequencia;
    $("auto-hora").value = c.hora;
    $("auto-ativa").checked = !!c.ativa;
    const marcados = new Set(c.datasets);
    autoSugestao = c.sugestao_diaria || [];
    const esp = c.frequencias || {};
    const opt = (v, t, atual) => `<option value="${v}"${atual === v ? " selected" : ""}>${t}</option>`;
    const grupos = new Map();
    c.disponiveis.forEach((d) => {
      const g = autoGrupoDe(d.slug);
      if (!grupos.has(g)) grupos.set(g, []);
      grupos.get(g).push(d);
    });
    $("auto-lista").innerHTML = [...grupos].map(([grupo, dados]) =>
      `<div class="auto-grupo"><h4>${esc(grupo)}</h4><div class="auto-itens">` + dados.map((d) =>
        `<label class="auto-item" title="${esc(d.nome)}"><input type="checkbox" class="auto-ck" value="${esc(d.slug)}"${marcados.has(d.slug) ? " checked" : ""}>` +
        `<span class="auto-nome">${esc(d.nome)}</span>` +
        `<select class="auto-f" data-slug="${esc(d.slug)}" aria-label="Frequência de ${esc(d.nome)}">${opt("", "padrão", esp[d.slug] || "")}${opt("diaria", "todo dia", esp[d.slug])}` +
        `${opt("semanal", "segunda", esp[d.slug])}${opt("mensal", "dia 1", esp[d.slug])}</select></label>`
      ).join("") + `</div></div>`
    ).join("");
    const nome = { diaria: "todo dia", semanal: "toda segunda-feira", mensal: "todo dia 1" };
    const cont = {};
    c.datasets.forEach((s) => { const f = esp[s] || c.frequencia; cont[f] = (cont[f] || 0) + 1; });
    const resumo = Object.keys(nome).filter((f) => cont[f]).map((f) => `${cont[f]} ${nome[f]}`).join(", ");
    if (c.ativa) poeEstado("auto-estado", `Ativo: ${c.datasets.length} dado(s) (${resumo}), às ${c.hora} (Belém).`, "ok");
    else poeEstado("auto-estado", "Desativado: nenhum dado se atualiza sozinho. Marque o que quer, salve e ligue “Atualizar sozinho”.");
  } catch (e) {
    poeEstado("auto-estado", "Não consegui consultar a atualização automática agora.", "erro");
  }
}
$("auto-todos").addEventListener("click", () => document.querySelectorAll(".auto-ck").forEach((c) => { c.checked = true; }));
$("auto-nenhum").addEventListener("click", () => document.querySelectorAll(".auto-ck").forEach((c) => { c.checked = false; }));
let autoSugestao = [];
$("auto-sugestao").addEventListener("click", () => {
  document.querySelectorAll(".auto-f").forEach((s) => { if (autoSugestao.includes(s.dataset.slug)) s.value = "diaria"; });
  toast("Sugestão aplicada: confira e clique em Salvar");
});
$("auto-salvar").addEventListener("click", async () => {
  const datasets = [...document.querySelectorAll(".auto-ck:checked")].map((c) => c.value);
  const frequencias = {};
  document.querySelectorAll(".auto-f").forEach((s) => { if (s.value) frequencias[s.dataset.slug] = s.value; });
  try {
    await api("/dados-automaticos", { method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ datasets, frequencias, frequencia: $("auto-freq").value, hora: $("auto-hora").value, ativa: $("auto-ativa").checked }) });
    toast("Atualização automática salva");
    loadAuto();
  } catch (e) { toast(e.message, true); }
});
loadAuto();

// ---------- Aviso por e-mail de arquivos novos ----------
// carrega UMA vez (nao em refreshAll: apagaria o que a pessoa esta digitando)
async function loadAviso() {
  try {
    const c = await api("/notificacoes");
    avisa("email", c);
    $("aviso-dest").value = (c.destinatarios || []).join(", ");
    $("aviso-url").value = c.url_painel || "";
    $("aviso-host").value = c.smtp_host || "";
    $("aviso-porta").value = c.smtp_porta || 587;
    $("aviso-user").value = c.smtp_usuario || "";
    $("aviso-rem").value = c.remetente || "";
    $("aviso-senha").value = "";
    $("aviso-ativa").checked = !!c.ativa;
    if (c.ativa) poeEstado("aviso-estado", `Ativo: ${c.destinatarios.length} destinatário(s) recebem um e-mail a cada coleta com arquivos novos.`, "ok");
    else poeEstado("aviso-estado", "Desativado: ninguém recebe aviso. Preencha, salve e ligue “Avisar”.");
    if (!c.smtp_host) $("aviso-smtp").open = true;
  } catch (e) {
    poeEstado("aviso-estado", "Não consegui consultar o aviso agora.", "erro");
  }
}
function dadosAviso() {
  return {
    destinatarios: $("aviso-dest").value, url_painel: $("aviso-url").value,
    smtp_host: $("aviso-host").value, smtp_porta: Number($("aviso-porta").value) || null,
    smtp_usuario: $("aviso-user").value, smtp_senha: $("aviso-senha").value,
    remetente: $("aviso-rem").value, ativa: $("aviso-ativa").checked,
  };
}
$("aviso-salvar").addEventListener("click", async () => {
  try {
    await api("/notificacoes", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(dadosAviso()) });
    toast("Aviso salvo");
    loadAviso();
  } catch (e) { toast(e.message, true); }
});
$("aviso-testar").addEventListener("click", async () => {
  $("aviso-testar").disabled = true;
  try {
    await api("/notificacoes", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(dadosAviso()) });
    const r = await api("/notificacoes/testar", { method: "POST" });
    toast("E-mail de teste enviado para " + r.enviado_para.join(", "));
  } catch (e) { toast(e.message, true); }
  finally { $("aviso-testar").disabled = false; loadAviso(); }
});
loadAviso();

// ---------- Google Drive: enviar os arquivos guardados ----------
let driveVistoEm = 0;
async function loadDrive(forcar) {
  if (!forcar && Date.now() - driveVistoEm < 30000) return;
  driveVistoEm = Date.now();
  try {
    const d = await api("/drive");
    avisa("drive", d);
    const ult = d.ultimo;
    let estado = d.conectado ? "Conta Google conectada." : "Conta Google ainda não conectada — abra “Conectar conta Google” abaixo.";
    if (ult) estado += ` Último envio: ${ult.situacao === "RUNNING" ? "em andamento" : ROTULOS[ult.situacao] || ult.situacao} — ${ult.texto}`;
    poeEstado("drive-estado", estado, d.conectado ? "ok" : "aviso");
    $("drive-enviar").disabled = !d.conectado || (ult && ult.situacao === "RUNNING");
    $("drive-desconectar").hidden = !d.conectado;
    if (!d.conectado) $("drive-conexao").open = true;
    const sel = $("drive-origem"), atual = sel.value;
    sel.innerHTML = '<option value="">todos os arquivos</option>' +
      d.pastas.map((p) => `<option value="${esc(p)}">só a pasta ${esc(p)}</option>`).join("");
    sel.value = d.pastas.includes(atual) ? atual : "";
  } catch (e) {
    poeEstado("drive-estado", "Não consegui consultar o Drive agora.", "erro");
  }
}

(function () {
  try { $("drive-link").value = localStorage.getItem("driveLink") || ""; } catch (e) {}
})();

$("drive-enviar").addEventListener("click", async () => {
  const link = $("drive-link").value.trim();
  if (!link) return toast("Cole o link da pasta do Drive", true);
  const sub = $("drive-origem").value;
  if (!(await confirmar({
    titulo: `Enviar ${sub ? "a pasta " + sub : "todos os arquivos guardados"} para esta pasta do Drive?`,
    texto: `${link}\n\nSó vai o que ainda não estiver lá. O andamento aparece em “Coleta agora”.`,
    sim: "Enviar",
  }))) return;
  $("drive-enviar").disabled = true;
  try {
    await api("/drive/enviar", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ link, subpasta: sub }) });
    try { localStorage.setItem("driveLink", link); } catch (e) {}
    toast("Envio para o Drive iniciado — acompanhe em “Coleta agora”");
    loadDrive(true); loadOverview(); loadProgressoTarefas();
  } catch (err) {
    toast(err.message, true);
    $("drive-enviar").disabled = false;
  }
});

$("drive-conectar").addEventListener("click", async () => {
  const token = $("drive-token").value.trim();
  if (!token) return toast("Cole o código do rclone authorize", true);
  try {
    await api("/drive/conectar", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token }) });
    $("drive-token").value = "";
    $("drive-conexao").open = false;
    toast("Conta Google conectada");
    loadDrive(true);
  } catch (err) { toast(err.message, true); }
});

$("drive-desconectar").addEventListener("click", async () => {
  if (!(await confirmar({
    titulo: "Desconectar a conta Google?",
    texto: "Os arquivos que já estão no Drive continuam lá.",
    sim: "Desconectar", perigo: true,
  }))) return;
  try { await api("/drive/desconectar", { method: "POST" }); toast("Conta desconectada"); loadDrive(true); }
  catch (err) { toast(err.message, true); }
});

// ---------- Relatório de coletas (o que foi baixado e o que não foi) ----------

const escHtml = (t) => String(t ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

function relQuery(extra = {}) {
  const q = new URLSearchParams();
  const v = { dataset: $("rel-dataset").value, orgao: $("rel-orgao").value.trim(), ano: $("rel-ano").value, situacao: $("rel-sit").value, ...extra };
  Object.entries(v).forEach(([k, val]) => val && q.set(k, val));
  return q.toString();
}

// data curta (dd/mm/aa hh:mm) para caber na tabela
const relData = (iso) =>
  iso ? new Date(iso).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", year: "2-digit", hour: "2-digit", minute: "2-digit" }).replace(",", "") : "—";

let relPrimeira = true;
let relUltimaQ = "";
let relRedesenha = () => {};
async function loadRelatorio() {
  try {
    const r = await api("/relatorio/cobertura?" + relQuery());
    if (relPrimeira) {
      $("rel-dataset").innerHTML = '<option value="">Todos os dados</option>' + r.filtros.datasets.map((d) => `<option value="${escHtml(d.slug)}">${escHtml(d.nome)}</option>`).join("");
      $("rel-ano").innerHTML = '<option value="">Todos os anos</option>' + r.filtros.anos.map((a) => `<option>${a}</option>`).join("");
      relPrimeira = false;
    }
    const x = r.resumo;
    if (!relQuery()) avisa("cobertura", x); // so o relatorio inteiro, sem filtro
    // um numero por ficha; "falharam" e "meses faltando" mudam de tom quando nao sao zero
    $("rel-resumo").innerHTML =
      `<span><b>${x.linhas}</b> linha(s)</span><span><b>${x.com_dados}</b> com dados</span><span><b>${x.sem_dados}</b> sem dados na fonte</span>` +
      `<span class="${x.falharam ? "ruim" : ""}"><b>${x.falharam}</b> falharam</span><span><b>${x.pendentes}</b> pendentes</span>` +
      `<span class="${x.com_lacunas ? "atencao" : ""}"><b>${x.com_lacunas}</b> com meses faltando</span><span><b>${fmtBytes(x.bytes)}</b> no total</span>`;
    const linhas = r.linhas;
    const qAtual = relQuery();
    if (qAtual !== relUltimaQ) { if (_pag.rel) _pag.rel.p = 0; relUltimaQ = qAtual; }
    relRedesenha = () => {
    $("rel-tbody").innerHTML = linhas.length
      ? fatia("rel", linhas, 15, $("rel-tbody").closest("table").parentElement, relRedesenha).map((l) => {
          const falha = l.falharam ? `<span class="n-ruim" title="${escHtml(l.periodos_com_falha.join(", "))}">${l.falharam}</span>` : "0";
          const falt = l.lacunas_n ? `<span class="n-atencao" title="${escHtml(l.lacunas.join(", "))}">${l.lacunas_n}</span>` : "0";
          return `<tr><td>${escHtml(l.nome)}</td><td class="nowrap"><b>${escHtml(l.orgao)}</b></td>` +
            `<td class="nowrap mono">${escHtml(l.de)}${l.ate && l.ate !== l.de ? " a " + escHtml(l.ate) : ""}</td>` +
            `<td>${l.com_dados}</td><td>${l.sem_dados}</td><td>${falha}</td><td>${l.pendentes}</td><td>${falt}</td>` +
            `<td class="nowrap">${fmtBytes(l.bytes)}</td><td class="nowrap mono">${relData(l.atualizado)}</td></tr>`;
        }).join("")
      : '<tr><td colspan="10" class="empty">nada com esses filtros</td></tr>';
    };
    relRedesenha();
    ["csv", "xlsx", "pdf", "pdf_orgaos"].forEach((f) => { $("rel-" + f).href = API + "/relatorio/cobertura?" + relQuery({ formato: f }); });
  } catch (err) {
    $("rel-tbody").innerHTML = `<tr><td colspan="10" class="empty">não consegui carregar o relatório: ${escHtml(err.message)}</td></tr>`;
  }
}

let relTimer = null;
["rel-dataset", "rel-ano", "rel-sit"].forEach((id) => $(id).addEventListener("change", loadRelatorio));
$("rel-orgao").addEventListener("input", () => { clearTimeout(relTimer); relTimer = setTimeout(loadRelatorio, 400); });
$("rel-atualizar").addEventListener("click", loadRelatorio);
loadRelatorio();

// ---------- Menu lateral: uma seção por vez ----------
const SECOES = { inicio: "Início", painel: "Painel", coletar: "Coletar", agenda: "Agendamentos", fontes: "Fontes",
                 documentos: "Documentos", relatorios: "Relatórios", envios: "Envios e avisos" };
// frase curta embaixo do titulo de cada secao
const SECOES_SUB = {
  inicio: "De onde os dados vêm, por onde passam e onde ficam.",
  painel: "O que está rodando, o que já foi guardado e o que falhou.",
  coletar: "Dispare uma coleta agora, ponha na fila ou cadastre uma fonte nova.",
  agenda: "O que o sistema atualiza sozinho, e quando.",
  fontes: "Os sites e as APIs de onde os arquivos vêm, com a agenda de cada um.",
  documentos: "Cada arquivo encontrado e a situação do download.",
  relatorios: "Cobertura das coletas, com exportação em CSV, Excel e PDF.",
  envios: "Aviso por e-mail e cópia dos arquivos para o Google Drive.",
};
let secaoAtual = null;
let entrandoTimer = null;
// em tela estreita o menu corre para o lado: traz o item ativo para dentro da faixa
// (mexe so na rolagem do proprio menu, nunca na da pagina)
function centraMenu() {
  const faixa = $("menu"), b = faixa.querySelector(".ativo");
  if (b && faixa.scrollWidth > faixa.clientWidth) faixa.scrollLeft = b.offsetLeft - (faixa.clientWidth - b.offsetWidth) / 2;
}
function irPara(secao, atualizaHash = true) {
  if (!SECOES[secao]) secao = "painel";
  const mudou = secao !== secaoAtual;
  secaoAtual = secao;
  document.body.dataset.secao = secao; // a abertura usa a tela inteira (inicio.css)
  document.querySelectorAll("[data-view]").forEach((el) => {
    const ativa = el.dataset.view === secao;
    el.classList.toggle("fora", !ativa);
    // .entrando: as barras de progresso crescem uma vez, na chegada (nunca na recarga de 5 s)
    el.classList.toggle("entrando", ativa && mudou);
  });
  if (mudou) {
    clearTimeout(entrandoTimer);
    entrandoTimer = setTimeout(() => document.querySelectorAll(".entrando").forEach((el) => el.classList.remove("entrando")), 1200);
  }
  document.querySelectorAll("#menu [data-ir]").forEach((b, posicao) => {
    const ativo = b.dataset.ir === secao;
    b.classList.toggle("ativo", ativo);
    if (ativo) $("menu").style.setProperty("--ativo", posicao); // o destaque desliza ate aqui (style.css)
    if (ativo) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  if (mudou) centraMenu();
  $("titulo-view").textContent = SECOES[secao];
  $("sub-view").textContent = SECOES_SUB[secao];
  document.title = `${SECOES[secao]} — Coletor de Dados Públicos`;
  try { localStorage.setItem("secao", secao); } catch (e) {}
  if (atualizaHash && location.hash !== "#" + secao) history.replaceState(null, "", "#" + secao);
  window.scrollTo(0, 0);
  if (mudou) avisa("secao", secao);
}
// Foco pelo teclado numa faixa que rola para o lado (menu em tela estreita, tabela larga):
// o navegador nao rola quando o elemento ja aparece em parte, e ele ficava cortado.
// So com Tab (um clique nao pode mexer no que esta debaixo do ponteiro) e so na rolagem
// da propria faixa, nunca na da pagina.
let focoPorTeclado = false;
let peloTeclado = false; // a ultima acao foi uma tecla (o e.detail do clique nao serve: no Firefox, Enter num link manda 1)
document.addEventListener("keydown", (e) => { peloTeclado = true; if (e.key === "Tab") focoPorTeclado = true; }, true);
document.addEventListener("pointerdown", () => { focoPorTeclado = peloTeclado = false; }, true);
document.addEventListener("focusin", (e) => {
  if (!focoPorTeclado || !e.target.closest) return;
  const faixa = e.target.closest("#menu, .tabela-rolavel");
  if (!faixa || faixa === e.target || faixa.scrollWidth <= faixa.clientWidth) return;
  const folga = 12;
  const f = faixa.getBoundingClientRect();
  const a = e.target.getBoundingClientRect();
  const sobraEsq = f.left + folga - a.left; // > 0: comeca antes da borda esquerda
  const sobraDir = a.right - (f.right - folga); // > 0: passa da borda direita
  if (sobraEsq > 0) faixa.scrollLeft -= sobraEsq;
  else if (sobraDir > 0) faixa.scrollLeft += Math.min(sobraDir, -sobraEsq); // sem esconder o comeco
});
// Faixa que rola e nao tem nada dentro onde o Tab pare: ela mesma recebe o foco, senao quem usa
// so o teclado nao alcanca as colunas escondidas. So enquanto rola de verdade.
function olhaFaixa(f, nome) {
  if (!("ResizeObserver" in window)) return;
  const olho = new ResizeObserver(() => {
    const rola = f.scrollWidth > f.clientWidth + 1 || f.scrollHeight > f.clientHeight + 1;
    if (rola && !f.querySelector("a[href], button, input, select")) {
      f.tabIndex = 0;
      f.setAttribute("role", "region");
      f.setAttribute("aria-label", nome);
    } else ["tabindex", "role", "aria-label"].forEach((x) => f.removeAttribute(x));
  });
  olho.observe(f);
  olho.observe(f.firstElementChild);
}
document.querySelectorAll(".tabela-rolavel").forEach((f) => {
  // o nome e o do ultimo titulo antes da tabela
  const antes = [...f.closest(".panel").querySelectorAll("h3, h4")].filter((h) => h.compareDocumentPosition(f) & Node.DOCUMENT_POSITION_FOLLOWING);
  olhaFaixa(f, "Tabela: " + antes[antes.length - 1].textContent.trim());
});
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-ir]");
  // com Ctrl, Shift ou Cmd o link abre em outra aba, como qualquer link
  if (!b || e.ctrlKey || e.metaKey || e.shiftKey) return;
  e.preventDefault();
  const secao = b.dataset.ir;
  // o que estava sob o foco some com a secao antiga: o foco vai para o conteudo da nova
  const vai = () => { irPara(secao); if (!b.getClientRects().length) $("conteudo").focus({ preventScroll: true }); };
  // pelo teclado a troca e imediata; com o ponteiro, o bloco clicado se abre na secao
  if (secao === secaoAtual || peloTeclado) return vai();
  const bloco = b.closest(".bloco");
  transforma(vai, {
    de: bloco, tipo: bloco ? "bloco" : "secao",
    para: () => document.querySelector(`[data-view="${secao}"] :is(.panel, .cards):not([hidden])`),
  });
});
window.addEventListener("hashchange", () => irPara(location.hash.slice(1), false));
(function () {
  let inicial = location.hash.slice(1);
  if (!SECOES[inicial]) {
    // a primeira visita comeca pela abertura; as seguintes, pela ultima secao usada
    try { inicial = localStorage.getItem("viuInicio") ? localStorage.getItem("secao") : "inicio"; } catch (e) {}
  }
  irPara(inicial, false);
  document.fonts?.ready.then(centraMenu); // a fonte chega depois e alarga o menu
  try { localStorage.setItem("viuInicio", "1"); } catch (e) {}
})();
