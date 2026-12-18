/* Abertura do painel (secao "Inicio"): o estado real de cada secao nos blocos, os textos que
   aparecem palavra por palavra e a assinatura que engorda perto do ponteiro.
   Os dados chegam pelos avisos do app.js (painel:resumo, painel:fontes...); so a lista de
   arquivos e pedida aqui. Usa $, esc, num, fmtBytes, ico, api e escuta, do app.js. */
(() => {
  "use strict";
  const raiz = document.querySelector(".inicio");
  if (!raiz) return;
  const plural = (n, um, varios) => `${num(n)} ${n === 1 ? um : varios}`;

  // ---------- textos por palavra ----------
  // titulo: as palavras sobem de dentro da linha. frase: acendem conforme a rolagem (inicio.css)
  raiz.querySelectorAll("[data-palavras]").forEach((no) => {
    const texto = no.textContent.trim();
    const palavras = texto.split(/\s+/);
    const titulo = /^H\d$/.test(no.tagName);
    no.textContent = "";
    no.style.setProperty("--n", palavras.length);
    if (titulo) no.setAttribute("aria-label", texto); // o leitor de tela le a frase, nao os pedacos
    palavras.forEach((p, i) => {
      const fora = document.createElement("span");
      fora.className = "palavra";
      fora.style.setProperty("--i", i);
      if (titulo) {
        fora.setAttribute("aria-hidden", "true");
        fora.appendChild(document.createElement("span")).textContent = p;
      } else fora.textContent = p;
      if (i) no.append(" ");
      no.append(fora);
    });
  });
  // o titulo se monta uma vez por visita
  try {
    if (sessionStorage.getItem("tituloVisto")) raiz.classList.add("ja-viu");
    sessionStorage.setItem("tituloVisto", "1");
  } catch (e) { /* sem armazenamento: anima sempre */ }
  escuta("secao", (secao) => { if (secao !== "inicio") raiz.classList.add("ja-viu"); });

  // ---------- o que esta acontecendo ----------
  escuta("resumo", (r) => {
    const a = r.agora[0];
    $("ini-sinal").classList.toggle("ligado", !!a);
    $("ini-agora").textContent = a ? a.nome : r.fila.aguardando ? "Iniciando a próxima coleta" : "Nada rodando agora";
    $("ini-agora-det").textContent = a
      ? (a.total > 1 ? `${num(a.feitos)} de ${num(a.total)} partes` : "em andamento, parte única")
      : `${plural(r.ultimas_24h.baixados, "arquivo", "arquivos")} nas últimas 24 horas`;
    $("ini-barra").hidden = !(a && a.total > 1);
    if (a) $("ini-barra-fill").style.setProperty("--p", fracao(a.percentual));

    const g = r.guardado;
    const guardados = g.arquivos == null ? "Espaço dos arquivos indisponível agora" : !g.arquivos ? "Nenhum arquivo guardado ainda" : `${plural(g.arquivos, "arquivo guardado", "arquivos guardados")}, ${fmtBytes(g.bytes)}`;
    $("ini-vivo-arquivos").textContent = guardados;
    $("ini-docs-n").textContent = guardados;
    $("ini-painel").textContent = a ? `${plural(r.agora.length, "coleta rodando", "coletas rodando")}` : "Nada rodando agora";
    $("ini-falhas").innerHTML = `<b>${num(r.falhas.total)}</b> ${r.falhas.total === 1 ? "falha" : "falhas"}`;
    $("ini-falhas").classList.toggle("ruim", r.falhas.total > 0);
  });

  // ---------- fontes ----------
  let fontes = [], auto = null;
  escuta("fontes", (lista) => {
    fontes = lista.filter((s) => s.is_ativa);
    const texto = fontes.length ? plural(fontes.length, "fonte ligada", "fontes ligadas") : "Nenhuma fonte ligada ainda";
    $("ini-fontes-n").textContent = texto;
    $("ini-vivo-fontes").textContent = texto;
    const cabem = 9, resto = fontes.length - cabem;
    $("ini-siglas").innerHTML = fontes.slice(0, cabem).map((s) => `<span class="chip">${esc(s.sigla)}</span>`).join("") +
      (resto > 0 ? `<span class="chip zero">mais ${resto}</span>` : "");
    $("ini-siglas").removeAttribute("aria-busy");
    desenhaRegua();
  });
  escuta("bases", (bases) => {
    // quatro bases prontas, uma de cada orgao
    const vistos = new Set();
    const prontas = bases.filter((b) => b.config && !vistos.has(b.nome.split(" — ")[0]) && vistos.add(b.nome.split(" — ")[0])).slice(0, 4);
    $("ini-bases").innerHTML = prontas.map((b, i) => {
      const [nome, detalhe] = b.nome.split(" — ");
      return `<li style="--k:${i}"><b>${esc(nome)}</b><span>${esc(detalhe || b.orgao)}</span></li>`;
    }).join("");
    $("ini-bases").removeAttribute("aria-busy");
  });

  // ---------- agendamentos: o dia em uma linha de 24 horas ----------
  const regua = $("ini-regua");
  const horaCerta = new Intl.DateTimeFormat("pt-BR", { timeZone: "America/Belem", hour: "2-digit", minute: "2-digit" });
  let largura = 0, agora = "";
  escuta("auto", (c) => { auto = c; desenhaRegua(); });
  escuta("resumo", () => { if (largura && horaCerta.format(new Date()) !== agora) desenhaRegua(); }); // o "agora" anda
  // a largura so existe com a secao na tela e muda com a janela: os rotulos dependem dela
  new ResizeObserver(() => { if (regua.offsetWidth !== largura) desenhaRegua(); }).observe(regua);
  function desenhaRegua() {
    if (!auto || !("fontes" in painelVivo)) return;
    const horas = new Map();
    const marca = (hora, nome) => horas.set(hora, [...(horas.get(hora) || []), nome]);
    const agendadas = fontes.filter((s) => s.agendada && s.agenda_hora);
    agendadas.forEach((s) => marca(s.agenda_hora.slice(0, 5), s.sigla));
    if (auto.ativa) marca(auto.hora.slice(0, 5), "dados abertos");
    const partes = [];
    if (agendadas.length) partes.push(`${plural(agendadas.length, "fonte", "fontes")} todo dia`);
    if (auto.ativa) partes.push(`${plural(auto.datasets.length, "dado aberto", "dados abertos")} às ${auto.hora}`);
    $("ini-agenda").textContent = partes.length ? partes.join(" e ") : "Nada agendado ainda. Escolha um horário e o sistema coleta sozinho.";
    const lugar = (hhmm) => { const [h, m] = hhmm.split(":").map(Number); return ((h * 60 + m) / 1440) * 100; };
    largura = regua.offsetWidth;
    if (!largura) return; // secao escondida: desenha quando ela aparecer
    agora = horaCerta.format(new Date());
    // rotulos: um por horario; os que se encostariam viram um so ("01:45 a 04:15")
    const rotulos = [];
    for (const h of [...horas.keys()].sort()) {
      rotulos.push({ de: h, ate: h });
      for (let i = rotulos.length - 1; i > 0; i--) {
        const [x, y] = [rotulos[i - 1], rotulos[i]].map((r) => ({ meio: ((lugar(r.de) + lugar(r.ate)) / 200) * largura, l: r.de === r.ate ? 38 : 96 }));
        if (y.meio - x.meio > (x.l + y.l) / 2 + 4) break;
        rotulos.splice(i - 1, 2, { de: rotulos[i - 1].de, ate: rotulos[i].ate });
      }
    }
    regua.innerHTML =
      [0, 6, 12, 18, 24].map((h) => `<span class="regua-h" style="left:${(h / 24) * 100}%">${h}h</span>`).join("") +
      `<i class="regua-agora" style="left:${lugar(agora)}%"></i>` +
      [...horas.keys()].map((h) => `<i class="regua-ponto" style="left:${lugar(h)}%"></i>`).join("") +
      rotulos.map((r) => `<b class="regua-rotulo" style="left:${(lugar(r.de) + lugar(r.ate)) / 2}%">${esc(r.de === r.ate ? r.de : `${r.de} a ${r.ate}`)}</b>`).join("");
  }

  // ---------- relatorio: quanto do que foi pedido tem dados ----------
  // partes = [classe da cor, quantidade, nome]; a cor nunca vai sozinha, o nome acompanha
  const legenda = (partes) => partes.map(([classe, n, nome]) => `<span class="${classe}"><b>${num(n)}</b> ${nome}</span>`).join("");
  escuta("cobertura", (x) => {
    const partes = [
      ["ok", x.com_dados, "com dados"], ["sem", x.sem_dados, "sem dados na fonte"],
      ["ruim", x.falharam, "com falha"], ["espera", x.pendentes, x.pendentes === 1 ? "pendente" : "pendentes"],
    ].filter(([, n]) => n > 0);
    $("ini-cobertura").innerHTML = legenda(partes) || "Nenhum dado aberto coletado ainda";
    $("ini-fatias").innerHTML = partes.map(([classe, n]) => `<i class="${classe}" style="flex-grow:${n}"></i>`).join("") || "<i class=\"nada\"></i>";
  });

  // ---------- envios ----------
  const estado = (id, ligado, texto) => { $(id).textContent = texto; $(id).className = ligado ? "ligado" : ""; };
  escuta("email", (c) => estado("ini-email", c.ativa, c.ativa ? "ligado" : "desligado"));
  escuta("drive", (d) => estado("ini-drive", d.conectado, d.conectado ? "conectado" : "não conectado"));

  // ---------- arquivos: os tres ultimos e o mosaico ----------
  const relativo = new Intl.RelativeTimeFormat("pt-BR", { numeric: "auto" });
  function haQuanto(iso) {
    const s = (new Date(iso) - Date.now()) / 1000;
    const [div, un] = [[86400, "day"], [3600, "hour"], [60, "minute"]].find(([d]) => Math.abs(s) >= d) || [1, "second"];
    return relativo.format(Math.round(s / div), un);
  }
  const SITUACAO = { SUCCESS: "ok", FAILED: "ruim", SEM_DADOS: "sem", PENDING: "espera", DESCARTADO: "espera" };
  let vistoEm = 0;
  async function carregaArquivos() {
    if (Date.now() - vistoEm < 30000) return; // a recarga do painel e a cada 5 s; a lista, a cada 30
    vistoEm = Date.now();
    try {
      const d = await api("/documents?size=60");
      const com = d.items.filter((i) => i.minio_path).slice(0, 3);
      $("ini-arquivos").innerHTML = com.length
        ? com.map((i) => {
            const nome = i.minio_path.split("/").pop();
            return `<li><span class="tipo">${esc((nome.split(".").pop() || "").slice(0, 4))}</span><b title="${esc(nome)}">${esc(nome)}</b><span>${fmtBytes(i.tamanho_bytes)}, ${haQuanto(i.downloaded_at || i.created_at)}</span></li>`;
          }).join("")
        : '<li class="nenhum">Nenhum arquivo ainda. O primeiro aparece aqui assim que chegar.</li>';
      $("ini-arquivos").removeAttribute("aria-busy");
      desenhaMosaico(d.items);
    } catch (e) {
      vistoEm = 0;
      if ($("ini-arquivos").querySelector(".osso")) $("ini-arquivos").innerHTML = '<li class="nenhum">Sem resposta da API.</li>';
    }
  }
  // um hexagono por arquivo, do mais novo para o mais antigo, com a cor da situacao; poucos arquivos, pecas maiores
  function desenhaMosaico(itens) {
    const porLinha = [8, 11, 14, 17].find((c) => itens.length <= c * (c / 4 + 1)) || 20;
    const r = 10, dx = r * Math.sqrt(3), dy = r * 1.5, linhas = Math.ceil(Math.max(24, itens.length) / porLinha);
    const hexagono = (raio) => `M${[0, 1, 2, 3, 4, 5].map((k) => `${(Math.sin((k * Math.PI) / 3) * raio).toFixed(2)} ${(-Math.cos((k * Math.PI) / 3) * raio).toFixed(2)}`).join("L")}Z`;
    const forma = hexagono(r * 0.9), lado = r * 0.9 * Math.sin(Math.PI / 3);
    const desenho = { sem: forma + hexagono(r * 0.56), ruim: `${forma}M-${lado} 1.3L${lado} -3.9V-1.3L-${lado} 3.9Z` }; // vazado e partido
    const casas = [...itens.map((i) => SITUACAO[i.status_download] || "espera"), ...Array(Math.max(0, 24 - itens.length)).fill("nada")];
    $("ini-mosaico").innerHTML = `<svg preserveAspectRatio="xMinYMid" viewBox="0 0 ${((porLinha + 0.5) * dx).toFixed(1)} ${(linhas * dy + r * 0.5).toFixed(1)}">` +
      casas.map((classe, n) => {
        const lin = Math.floor(n / porLinha), col = n % porLinha;
        return `<path class="${classe}" d="${desenho[classe] || forma}" transform="translate(${(dx * (col + 0.5 + (lin & 1) / 2)).toFixed(1)} ${(dy * lin + r).toFixed(1)})"/>`;
      }).join("") + "</svg>";
    const conta = (classe) => itens.filter((i) => (SITUACAO[i.status_download] || "espera") === classe).length;
    const partes = [["ok", conta("ok"), "baixados"], ["ruim", conta("ruim"), "com falha"], ["sem", conta("sem"), "sem dados na fonte"], ["espera", conta("espera"), "na espera"]].filter(([, n]) => n);
    $("ini-mosaico-leg").innerHTML = partes.length > 1 ? legenda(partes) : "";
  }
  const naTela = () => document.body.dataset.secao === "inicio";
  escuta("secao", () => { if (naTela()) carregaArquivos(); });
  escuta("resumo", () => { if (naTela()) carregaArquivos(); });

  // a API nao respondeu: os ossos nao podem ficar brilhando para sempre. Um recado por bloco; o resto fica vazio
  escuta("semApi", () => {
    raiz.querySelectorAll(".bloco, .cartao-solto, .passo-vivo").forEach((bloco) => {
      const donos = new Set([...bloco.querySelectorAll(".osso")].map((o) => o.closest("[id]")));
      [...donos].forEach((dono, i) => { dono.textContent = i ? "" : "Sem resposta da API"; dono.removeAttribute("aria-busy"); });
    });
  });

  // ---------- assinatura: cada letra engorda conforme o ponteiro chega perto ----------
  const nome = $("assinatura");
  const base = nome.firstElementChild;
  const letras = [...base.textContent].map((c) => {
    const s = document.createElement("span");
    s.textContent = c === " " ? "\u00a0" : c;
    return { s, peso: 300, meio: 0 };
  });
  base.replaceChildren(...letras.map((l) => l.s));
  const menos = matchMedia("(prefers-reduced-motion: reduce)");
  let px = null, onda = -1, quadro = 0, antes = 0;
  const mede = () => { const x0 = base.getBoundingClientRect().left; letras.forEach((l) => { const b = l.s.getBoundingClientRect(); l.meio = b.left - x0 + b.width / 2; }); };
  function anda(agora) {
    quadro = 0;
    const dt = Math.min(0.25, Math.max(0.001, (agora - antes) / 1000));
    antes = agora;
    const largura = base.offsetWidth;
    if (onda >= 0) { onda += dt / 1.5; if (onda > 1.25) onda = -1; } // uma passada ao entrar na tela
    const foco = px != null ? px : onda >= 0 ? (onda * 1.2 - 0.1) * largura : null;
    const alcance = largura / 9;
    let mexendo = onda >= 0;
    for (const l of letras) {
      const alvo = foco == null ? 300 : 300 + 500 * Math.exp(-((l.meio - foco) ** 2) / (2 * alcance * alcance));
      l.peso += (alvo - l.peso) * (1 - Math.exp(-dt / 0.09));
      if (Math.abs(alvo - l.peso) > 1) mexendo = true; else l.peso = alvo;
      l.s.style.fontWeight = Math.round(l.peso);
    }
    if (mexendo) quadro = requestAnimationFrame(anda);
  }
  const pede = () => { if (!quadro) { antes = performance.now() - 16; quadro = requestAnimationFrame(anda); } };
  if (!menos.matches) {
    new IntersectionObserver(([v]) => {
      if (!v.isIntersecting) return;
      mede();
      onda = 0;
      pede();
    }, { threshold: 0.6 }).observe(nome);
    nome.addEventListener("pointermove", (e) => {
      if (e.pointerType !== "mouse") return;
      if (px == null) mede();
      onda = -1;
      px = e.clientX - base.getBoundingClientRect().left;
      pede();
    });
    nome.addEventListener("pointerleave", () => { px = null; pede(); });
  }
})();
