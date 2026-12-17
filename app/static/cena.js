/* Abertura do painel: o mapa do Para em hexagonos, desenhado num <canvas>.
   Conforme a pagina rola, as mesmas pecas contam o caminho de um dado:
     etapa 0    mapa em relevo (a abertura)
     etapa 0,5  mapa ao fundo, atras da frase
     etapa 1    as fontes se ligam ao mapa
     etapa 2    os dados chegam, municipio por municipio
     etapa 3    o mapa vira tabela (144 municipios = 12 x 12)
     etapa 4    a tabela vira arquivos (CSV, Excel e PDF)
   Entre uma e outra a etapa e um numero quebrado, tirado da posicao da rolagem: voltar a
   pagina desfaz tudo. O mapa vem de mapa-para.json (ferramentas/gerar_mapa_para.py).
   So desenha quando algo muda; parado, nao gasta nada. Sem biblioteca. */
(() => {
  "use strict";
  const el = (id) => document.getElementById(id);
  const cena = el("cena");
  const tela = el("cena-mapa");
  const ctx = tela && tela.getContext("2d");
  if (!cena || !ctx) return;

  const palco = tela.parentElement;
  const lateral = document.querySelector(".lateral");
  const texto = cena.querySelector(".abertura-texto");
  const frase = cena.querySelector(".frase");
  const passos = [...cena.querySelectorAll(".passo-cena")];
  const trilho = cena.querySelector(".trilho-feito");
  const dica = el("cena-dica");
  const caixaFontes = el("cena-fontes");
  const camadas = [...cena.querySelectorAll("[data-prof]")].map((no) => ({ no, prof: Number(no.dataset.prof) }));
  const poucoMovimento = matchMedia("(prefers-reduced-motion: reduce)");

  // ---------- contas ----------
  const limita = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
  const entre = (a, b, t) => a + (b - a) * t;
  const suave = (t) => t * t * (3 - 2 * t); // 0 a 1, devagar nas pontas
  const trecho = (v, a, b) => suave(limita((v - a) / (b - a)));
  const vaiVem = (t) => (t < 0.5 ? 4 * t * t * t : 1 - (-2 * t + 2) ** 3 / 2);

  // ---------- estado ----------
  let n = 0; // quantidade de hexagonos
  let px, py, dono; // posicao no mapa e municipio de cada um
  let nomes = [], codigos = [], tons = [], aneis = [];
  let raio = 20;
  let centroDe = []; // centro de cada municipio no mapa
  let chegada = []; // etapa 2: em que momento (0 a 1) o dado chega em cada municipio
  let distBelem = null; // abertura: o mapa nasce a partir da capital
  let sx, sy; // ultima posicao de cada hexagono na tela (para achar o que esta sob o ponteiro)

  let W = 0, H = 0, esq = 0, larg = 0, topo = 0, nitidez = 1, qualidade = 1;
  let estreita = false; // textos embaixo e desenho em cima (celular); quem decide e o inicio.css
  let livre = { x: 0, l: 0, y: 0 }; // etapas 1 a 4: area do desenho, ao lado (ou acima) do cartao de texto
  let inicioCena = 0, chaves = [], nos = [];
  let etapa = 0, etapaAlvo = 0, rolado = 0;
  let visivel = false, quadro = 0, antes = 0, acordado = 0, dormindo = true;
  let leve = document.documentElement.classList.contains("leve"); // computador que nao acompanha (efeitos.js)
  let tempo = 0, vida = 0, abre = 0;
  let alvos = []; // etapa 1: onde cada fonte se liga no mapa
  let fontes = [];
  let coletando = false, proximoPulso = 0;
  const pulso = new Float32Array(144);
  const rato = { x: 0, y: 0, vx: 0, vy: 0, dentro: false, forca: 0 };
  const giro = { y: 0, x: 0 }; // camera seguindo o ponteiro
  let sobre = -1; // municipio sob o ponteiro
  let gasto = 0, medidos = 0; // para baixar a nitidez em maquina fraca

  // ---------- cores (vem do CSS, uma vez por tema) ----------
  let cor = null;
  const rgb = (texto) => {
    const t = texto.trim().replace("#", "");
    return [0, 2, 4].map((i) => parseInt(t.slice(i, i + 2), 16));
  };
  function leCores() {
    const estilo = getComputedStyle(document.documentElement);
    const le = (nome) => rgb(estilo.getPropertyValue("--cena-" + nome));
    cor = {
      tons: [1, 2, 3, 4, 5].map((i) => le("tom-" + i)),
      vazio: le("vazio"), luz: le("luz"), anel: le("anel"), folha: le("folha"), fio: le("fio"), texto: le("texto"),
      escuro: document.documentElement.dataset.tema === "escuro",
    };
  }
  const textoDaCor = [];
  function pinta(r, g, b) {
    const chave = ((r >> 2) << 12) | ((g >> 2) << 6) | (b >> 2);
    return textoDaCor[chave] || (textoDaCor[chave] = `rgb(${r | 0},${g | 0},${b | 0})`);
  }
  const alfa = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a.toFixed(3)})`;

  // ---------- medidas ----------
  function mede() {
    const caixa = palco.getBoundingClientRect();
    if (!caixa.width) return;
    W = caixa.width;
    H = caixa.height;
    const menu = lateral.getBoundingClientRect(), coluna = menu.height > menu.width; // no celular o menu e uma faixa
    esq = coluna ? menu.right - caixa.left : 0;
    topo = coluna ? 84 : menu.height;
    larg = W - esq;
    const modo = getComputedStyle(cena);
    estreita = modo.getPropertyValue("--passos").trim() === "pilha";
    const aberturaPilha = modo.getPropertyValue("--abertura").trim() === "pilha";
    if (estreita) livre = { x: esq + larg * 0.06, l: larg * 0.88, y: topo + (H - topo) * 0.27 };
    else {
      const x = passos[0].firstElementChild.getBoundingClientRect().right - caixa.left + 34;
      livre = { x, l: W - 36 - x, y: H * 0.53 };
    }
    poeCamera(aberturaPilha);
    nitidez = Math.min(window.devicePixelRatio || 1, leve ? 1 : 2, Math.sqrt(5e6 / (W * H))) * (leve ? 0.7 : qualidade);
    tela.width = Math.round(W * nitidez);
    tela.height = Math.round(H * nitidez);

    const y0 = cena.getBoundingClientRect().top + scrollY;
    inicioCena = y0;
    // posicao da rolagem em que o meio do bloco fica na altura de leitura
    const meio = (no, fracao) => {
      const b = no.getBoundingClientRect();
      return b.top + scrollY - y0 + b.height / 2 - H * fracao;
    };
    chaves = [[0, 0], [meio(frase, 0.5), 0.5], ...passos.map((p, i) => [meio(p.firstElementChild, estreita ? 0.74 : 0.5), i + 1])];
    poeFontes();
    rola();
  }

  // de rolagem para etapa: em volta de cada parada a cena fica quieta; a mudanca e no meio do caminho
  function etapaDe(y) {
    if (y <= 0 || !chaves.length) return 0;
    for (let i = 1; i < chaves.length; i++) {
      const [ya, ea] = chaves[i - 1];
      const [yb, eb] = chaves[i];
      if (y < yb) {
        const t = (y - ya) / (yb - ya);
        const espera = i === 1 ? 0.04 : 0.24;
        return entre(ea, eb, suave(limita((t - espera) / (0.8 - espera))));
      }
    }
    return chaves[chaves.length - 1][1];
  }

  function rola() {
    rolado = scrollY - inicioCena;
    etapaAlvo = etapaDe(rolado);
    if (poucoMovimento.matches) etapaAlvo = etapaAlvo < 0.25 ? 0 : etapaAlvo < 0.75 ? 0.5 : Math.round(etapaAlvo);
    acorda();
  }
  function acorda() {
    acordado = performance.now();
    pede();
  }
  function pede() {
    if (quadro) return;
    if (!visivel || !n) { dormindo = true; return; }
    if (dormindo) { dormindo = false; antes = performance.now() - 16; } // o tempo parado nao conta
    quadro = requestAnimationFrame(desenha);
  }

  // ---------- camera de cada etapa ----------
  // cada parada: etapa, centro x e y, escala, inclinacao, opacidade do desenho, forca das curvas em volta
  function poeCamera(aberturaPilha) {
    const grande = Math.min(H * 0.95, larg * 0.68) / 1000;
    const perto = Math.min(livre.l * (estreita ? 0.88 : 0.9), H * (estreita ? 0.46 : 0.8)) / 1000;
    const meio = livre.x + livre.l / 2;
    // empilhado: o mapa comeca logo abaixo do texto, sem passar do fim da janela (altura dele = 0,62 da largura)
    const fimTexto = texto.offsetTop + texto.offsetHeight, meiaAltura = larg * 0.94 * 0.31;
    nos = [
      aberturaPilha ? [0, esq + larg * 0.53, Math.min(fimTexto + meiaAltura + 12, H - meiaAltura - 16), (larg * 0.94) / 1000, 0.9, 1, 1] : [0, esq + larg * 0.7, H * 0.55, grande, 0.9, 1, 1],
      [0.5, esq + larg * 0.5, H * 0.54, Math.max(grande * 1.5, (larg * 0.98) / 1000, (H * 0.8) / 1000), 1.06, 0.16, 0.6],
      [1, meio, livre.y, perto, 0.66, 1, 0.55],
      [2, meio, livre.y, perto * 1.06, 0.54, 1, 0.75],
      [4, meio, livre.y, perto * 1.06, 0.54, 1, 0],
    ];
  }
  function camera(e) {
    let i = 1;
    while (i < nos.length - 1 && e > nos[i][0]) i++;
    const a = nos[i - 1], b = nos[i];
    const t = limita((e - a[0]) / (b[0] - a[0]));
    const v = a.map((x, k) => entre(x, b[k], t));
    return { x: v[1], y: v[2], s: v[3], incl: v[4], opaco: v[5], anel: v[6] };
  }

  // onde a tabela e os arquivos ficam na tela
  function quadroTabela() {
    const l = Math.min(livre.l, estreita ? 560 : 660, H * 0.86);
    const cab = l < 460 ? 16 : 22;
    const alt = l * 0.6;
    const x = livre.x + (livre.l - l) / 2;
    const y = livre.y - alt / 2;
    return { x, y, l, alt, cab, cw: (l - cab) / 12, ch: (alt - cab) / 12 };
  }
  const ROTULOS = ["CSV", "Excel", "PDF"];
  function folhas() {
    const t = quadroTabela();
    const l = t.l * 0.305;
    const alt = l * 1.4;
    const meio = t.y + t.alt / 2;
    return [0, 1, 2].map((i) => ({ x: t.x + (t.l - l) * (i / 2), y: meio - alt / 2 + (i === 1 ? -t.l * 0.035 : t.l * 0.025), l, alt, cab: alt * 0.2 }));
  }
  const acaso = (m) => ((Math.sin(m * 91.7) * 43758.5453) % 1 + 1) % 1; // sempre o mesmo numero para o mesmo m
  // cada municipio vira um pedaco de linha de um dos tres arquivos (48 por arquivo, 12 linhas de 4)
  function linhaDeArquivo(m, fs) {
    const f = Math.floor(m / 48), r = m % 48, lin = Math.floor(r / 4), col = r % 4;
    const b = fs[f], margem = b.l * 0.1, util = b.l - margem * 2, passo = util / 4, altura = (b.alt - b.cab - margem) / 12;
    const sobra = f === 1 ? 0.9 : f === 0 ? 0.45 + acaso(m) * 0.4 : col === 3 && acaso(lin + 7) > 0.35 ? 0.35 : 1.02;
    const lw = passo * sobra;
    return { x: b.x + margem + passo * col + lw / 2, y: b.y + b.cab + altura * (lin + 0.5), l: lw, a: altura * (f === 1 ? 0.78 : 0.42) };
  }

  // ---------- fontes em volta do mapa (etapa 1) ----------
  const LUGARES = [[-0.5, -0.38], [0.5, -0.36], [-0.56, 0.02], [0.56, 0.04], [-0.46, 0.38], [0.44, 0.4], [-0.14, -0.5], [0.2, -0.5]];
  const LUGARES_ESTREITA = [[-0.34, -0.44], [0.34, -0.4], [-0.36, 0.34], [0.36, 0.32]];
  function poeFontes() {
    if (!caixaFontes) return;
    const lugares = estreita ? LUGARES_ESTREITA : LUGARES;
    const c = camera(1);
    const largura = c.s * 1000 * (estreita ? 1.2 : 1.08), altura = c.s * 1000 * (estreita ? 0.94 : 0.9);
    caixaFontes.textContent = "";
    alvos = fontes.slice(0, lugares.length).map((nome, i) => {
      const [fx, fy] = lugares[i];
      const no = document.createElement("span");
      no.className = "vidro fonte-solta";
      no.textContent = nome;
      no.style.setProperty("--i", i);
      caixaFontes.appendChild(no);
      const meia = no.offsetWidth / 2;
      const x = limita(c.x + fx * largura, livre.x + meia, livre.x + livre.l - meia), y = limita(c.y + fy * altura, topo + 18, H - 40);
      no.style.transform = `translate(-50%, -50%) translate(${Math.round(x)}px, ${Math.round(y)}px)`;
      return { x, y, peca: maisPerto(fx * 560, fy * 560) };
    });
    calculaChegada();
  }
  function maisPerto(x, y) {
    let melhor = 0, d0 = Infinity;
    for (let i = 0; i < n; i++) {
      const d = (px[i] - x) ** 2 + (py[i] - y) ** 2;
      if (d < d0) { d0 = d; melhor = i; }
    }
    return melhor;
  }
  function calculaChegada() {
    if (!n) return;
    const pontos = alvos.length ? alvos.map((a) => [px[a.peca], py[a.peca]]) : [[0, 0]];
    const d = centroDe.map(([x, y]) => Math.min(...pontos.map(([a, b]) => Math.hypot(a - x, b - y))));
    const maior = Math.max(...d) || 1;
    chegada = d.map((v, m) => (v / maior) * 0.82 + acaso(m) * 0.18);
  }

  // ---------- desenho ----------
  const V = new Float32Array(12); // os 6 cantos do hexagono, ja inclinados
  function desenha(agora) {
    quadro = 0;
    const dt = limita((agora - antes) / 1000, 0.001, 0.25);
    antes = agora;
    const t0 = performance.now();
    const quieto = poucoMovimento.matches;
    let mexendo = false;

    // rolagem, camera e ponteiro chegam ao alvo com amortecimento (nunca pulam)
    const falta = etapaAlvo - etapa;
    if (quieto || Math.abs(falta) < 0.0005) etapa = etapaAlvo;
    else { etapa += falta * (1 - Math.exp(-dt / 0.11)); mexendo = true; }
    const forcaAlvo = rato.dentro && etapa < 2.2 ? 1 : 0;
    rato.forca += (forcaAlvo - rato.forca) * (1 - Math.exp(-dt / 0.16));
    rato.vx += (rato.x - rato.vx) * (1 - Math.exp(-dt / 0.07));
    rato.vy += (rato.y - rato.vy) * (1 - Math.exp(-dt / 0.07));
    if (Math.abs(forcaAlvo - rato.forca) > 0.004 || Math.abs(rato.x - rato.vx) + Math.abs(rato.y - rato.vy) > 0.4) mexendo = true;
    const giroY = quieto || !rato.dentro ? 0 : ((rato.x - esq) / larg - 0.5) * 0.2;
    const giroX = quieto || !rato.dentro ? 0 : (rato.y / H - 0.5) * -0.11;
    giro.y += (giroY - giro.y) * (1 - Math.exp(-dt / 0.28));
    giro.x += (giroX - giro.x) * (1 - Math.exp(-dt / 0.28));
    if (Math.abs(giroY - giro.y) + Math.abs(giroX - giro.x) > 0.0006) mexendo = true;

    // a onda do relevo so anda enquanto alguem mexe na pagina; cinco segundos parada e ela assenta
    const vidaAlvo = !quieto && !leve && agora - acordado < 5000 ? 1 : 0;
    vida += (vidaAlvo - vida) * (1 - Math.exp(-dt / 0.9));
    if (vida > 0.004 || vidaAlvo) mexendo = true;
    tempo += dt * vida;
    if (abre < 1) { abre = quieto ? 1 : Math.min(1, abre + dt / 1.7); mexendo = true; }

    // coleta em andamento: de tempos em tempos um municipio acende
    if (coletando && !quieto && etapa < 2.5 && el("autorefresh").checked) {
      if (agora > proximoPulso) { pulso[(Math.random() * 144) | 0] = 1; proximoPulso = agora + 520; }
      mexendo = true;
    }
    for (let m = 0; m < 144; m++) if (pulso[m] > 0.003) { pulso[m] *= Math.exp(-dt / 0.55); mexendo = true; } else pulso[m] = 0;

    const c = camera(etapa);
    const incl = c.incl + giro.x;
    const cosY = Math.cos(giro.y), senY = Math.sin(giro.y), cosP = Math.cos(incl), senP = Math.sin(incl);
    const s = c.s, persp = 0.00036;
    ctx.setTransform(nitidez, 0, 0, nitidez, 0, 0);
    ctx.clearRect(0, 0, W, H);
    tela.style.opacity = c.opaco.toFixed(3);

    const emTabela = limita(etapa - 2); // 0 = mapa, 1 = tabela
    const emArquivo = limita(etapa - 3); // 0 = tabela, 1 = arquivos
    if (c.anel > 0.01) desenhaAneis(c, cosY, senY, cosP, senP, persp);
    const tab = quadroTabela(), fs = folhas();
    if (emTabela > 0) desenhaFolhas(tab, fs, trecho(emTabela, 0.1, 0.6), trecho(emArquivo, 0.05, 0.6));

    for (let k = 0; k < 6; k++) {
      const a = (k * Math.PI) / 3, vx = Math.sin(a) * raio * 0.95, vy = -Math.cos(a) * raio * 0.95;
      V[k * 2] = (vx * cosY - vy * senY) * s;
      V[k * 2 + 1] = (vx * senY + vy * cosY) * cosP * s;
    }

    const chegando = trecho(etapa, 1.12, 1.95) * 1.22; // frente da onda de dados
    const apaga = trecho(etapa, 0.5, 0.92);
    const aberto = suave(abre);
    const alcance = estreita ? 48 : 78;
    const ondaForca = 10 * (0.35 + 0.65 * vida);
    let achado = -1, menorD = 24 * 24;
    const umPorMunicipio = emTabela >= 1; // ja empilhados: basta desenhar um de cada
    let ultimoDesenhado = null;
    if (umPorMunicipio) ultimoDesenhado = new Uint8Array(144);

    for (let i = 0; i < n; i++) {
      const m = dono[i];
      if (umPorMunicipio) { if (ultimoDesenhado[m]) continue; ultimoDesenhado[m] = 1; }
      const x = px[i], y = py[i];
      const X = x * cosY - y * senY, Y = x * senY + y * cosY;
      const f = 1 / (1 - Y * senP * persp);
      let cx = c.x + X * s * f, base = c.y + Y * cosP * s * f;

      // nascimento: do encontro do rio com o mar para dentro do estado
      const nasce = aberto >= 1 ? 1 : limita((aberto * 1.55 - distBelem[i]) / 0.55);
      if (nasce <= 0) { sx[i] = -1e4; continue; }

      const ld = cx - rato.vx, ad = base - rato.vy, d2 = ld * ld + ad * ad;
      const perto = rato.forca > 0.004 ? Math.exp(-d2 / (2 * alcance * alcance)) * rato.forca : 0;
      const onda = Math.sin(x * 0.0074 + tempo * 1.05) * Math.cos(y * 0.0061 - tempo * 0.8) + 0.5 * Math.sin((x + y) * 0.0046 - tempo * 0.6);
      const chegou = etapa <= 0.5 ? 1 : etapa < 1 ? 1 - apaga : limita((chegando - chegada[m]) / 0.2);
      const acabaDeChegar = etapa > 1 && etapa < 2.2 ? chegou * (1 - chegou) * 4 : 0;

      // da posicao no mapa para a celula da tabela, e dela para a linha do arquivo
      let t = 0, u = 0;
      if (emTabela > 0) {
        t = emTabela >= 1 ? 1 : vaiVem(limita((emTabela * 1.7 - (m / 143) * 0.7)));
        if (emArquivo > 0) u = emArquivo >= 1 ? 1 : vaiVem(limita(emArquivo * 1.6 - ((m % 48) / 47) * 0.45 - Math.floor(m / 48) * 0.07));
      }
      let altura = ((17 + onda * ondaForca) * (0.3 + 0.7 * chegou) + perto * 62 + pulso[m] * 46 + acabaDeChegar * 34) * (1 - t) * nasce;
      if (altura < 2) altura = 2 * (1 - t);
      const alt = altura * senP * s * f;
      let cy = base - alt;
      let escala = f * (0.45 + 0.55 * nasce);
      let lw = 0, la = 0;
      if (t > 0) {
        const gx = m % 12, gy = (m / 12) | 0;
        let ax = tab.x + tab.cab + tab.cw * (gx + 0.5), ay = tab.y + tab.cab + tab.ch * (gy + 0.5);
        lw = tab.cw - 3; la = tab.ch - 3;
        if (u > 0) {
          const q = linhaDeArquivo(m, fs);
          const voo = Math.sin(Math.PI * u) * (estreita ? 12 : 22);
          ax = entre(ax, q.x, u); ay = entre(ay, q.y, u) - voo;
          lw = entre(lw, q.l, u); la = entre(la, q.a, u);
        }
        const voo = Math.sin(Math.PI * t);
        cx = entre(cx, ax, t);
        cy = entre(cy, ay, t) - voo * (estreita ? 24 : 54);
        escala *= 1 + voo * 0.25;
      }
      sx[i] = cx; sy[i] = cy;
      if (rato.dentro && nasce >= 1) {
        const rx = cx - rato.x, ry = cy - rato.y, d = rx * rx + ry * ry;
        if (d < menorD) { menorD = d; achado = m; }
      }

      // cor: tom do municipio, apagado enquanto o dado nao chega, mais claro perto do ponteiro
      const tom = cor.tons[tons[m]];
      const luz = limita(perto * 0.62 + pulso[m] * 0.8 + acabaDeChegar * 0.7 + (onda - 0.2) * 0.1 * (1 - t) + (m === sobre ? 0.28 : 0));
      let r = entre(cor.vazio[0], tom[0], chegou), g = entre(cor.vazio[1], tom[1], chegou), b = entre(cor.vazio[2], tom[2], chegou);
      r = entre(r, cor.luz[0], luz); g = entre(g, cor.luz[1], luz); b = entre(b, cor.luz[2], luz);
      if (nasce < 1) ctx.globalAlpha = nasce;

      if (t <= 0) {
        // as duas faces de baixo do prisma, depois o topo
        const k = escala, b0 = alt, claro = 1 - chegou;
        ctx.fillStyle = pinta(r * (0.74 + 0.19 * claro), g * (0.78 + 0.16 * claro), b * (0.76 + 0.17 * claro));
        ctx.beginPath();
        ctx.moveTo(cx + V[4] * k, cy + V[5] * k); ctx.lineTo(cx + V[6] * k, cy + V[7] * k);
        ctx.lineTo(cx + V[6] * k, cy + V[7] * k + b0); ctx.lineTo(cx + V[4] * k, cy + V[5] * k + b0);
        ctx.fill();
        ctx.fillStyle = pinta(r * (0.56 + 0.3 * claro), g * (0.62 + 0.25 * claro), b * (0.6 + 0.27 * claro));
        ctx.beginPath();
        ctx.moveTo(cx + V[6] * k, cy + V[7] * k); ctx.lineTo(cx + V[8] * k, cy + V[9] * k);
        ctx.lineTo(cx + V[8] * k, cy + V[9] * k + b0); ctx.lineTo(cx + V[6] * k, cy + V[7] * k + b0);
        ctx.fill();
        ctx.fillStyle = pinta(r, g, b);
        ctx.beginPath();
        ctx.moveTo(cx + V[0] * k, cy + V[1] * k);
        for (let v = 2; v < 12; v += 2) ctx.lineTo(cx + V[v] * k, cy + V[v + 1] * k);
        ctx.fill();
      } else {
        // o hexagono se abre em retangulo: as duas pontas descem para o meio das bordas
        const l2 = lw / 2, a2 = la / 2;
        ctx.fillStyle = pinta(r, g, b);
        ctx.beginPath();
        ctx.moveTo(cx + entre(V[0] * escala, 0, t), cy + entre(V[1] * escala, -a2, t));
        ctx.lineTo(cx + entre(V[2] * escala, l2, t), cy + entre(V[3] * escala, -a2, t));
        ctx.lineTo(cx + entre(V[4] * escala, l2, t), cy + entre(V[5] * escala, a2, t));
        ctx.lineTo(cx + entre(V[6] * escala, 0, t), cy + entre(V[7] * escala, a2, t));
        ctx.lineTo(cx + entre(V[8] * escala, -l2, t), cy + entre(V[9] * escala, a2, t));
        ctx.lineTo(cx + entre(V[10] * escala, -l2, t), cy + entre(V[11] * escala, -a2, t));
        ctx.fill();
      }
      if (nasce < 1) ctx.globalAlpha = 1;
    }
    if (etapa > 0.55 && etapa < 2.3) desenhaLigacoes();

    mostraDica(achado);
    moveDom(quieto);
    ajustaNitidez(performance.now() - t0, dt);
    if (mexendo) pede();
    else dormindo = true;
  }

  function desenhaAneis(c, cosY, senY, cosP, senP, persp) {
    const forca = c.anel * suave(limita(abre * 1.3 - 0.2));
    if (forca <= 0.01) return;
    ctx.lineJoin = "round";
    for (let j = aneis.length - 1; j >= 0; j--) {
      const p = aneis[j], z = -(j + 1) * 26, total = p.length / 2;
      const ponto = (i) => {
        const x = p[(i % total) * 2], y = p[(i % total) * 2 + 1];
        const X = x * cosY - y * senY, Y = x * senY + y * cosY, f = 1 / (1 - (Y * senP + z * cosP) * persp);
        return [c.x + X * c.s * f, c.y + (Y * cosP - z * senP) * c.s * f];
      };
      ctx.beginPath();
      let a = ponto(0), b = ponto(1);
      ctx.moveTo((a[0] + b[0]) / 2, (a[1] + b[1]) / 2);
      for (let i = 1; i <= total; i++) {
        a = ponto(i); b = ponto(i + 1);
        ctx.quadraticCurveTo(a[0], a[1], (a[0] + b[0]) / 2, (a[1] + b[1]) / 2);
      }
      ctx.closePath();
      ctx.fillStyle = alfa(cor.anel, (cor.escuro ? 0.05 : 0.045) * forca);
      ctx.fill();
      ctx.lineWidth = 1;
      ctx.strokeStyle = alfa(cor.anel, (0.42 - j * 0.048) * forca);
      ctx.stroke();
    }
  }

  function retangulo(x, y, l, a, r) {
    ctx.beginPath();
    if (ctx.roundRect) ctx.roundRect(x, y, l, a, r);
    else ctx.rect(x, y, l, a);
  }
  function desenhaFolhas(tab, fs, mostraTabela, mostraArquivos) {
    const fonte = '"Plus Jakarta Sans Variable", system-ui, sans-serif';
    const a = mostraTabela * (1 - mostraArquivos);
    if (a > 0.01) {
      ctx.globalAlpha = a;
      retangulo(tab.x - 8, tab.y - 8, tab.l + 16, tab.alt + 16, 14);
      ctx.fillStyle = alfa(cor.folha, 1); ctx.fill();
      ctx.lineWidth = 1; ctx.strokeStyle = alfa(cor.fio, 1); ctx.stroke();
      // letras e numeros das bordas, como numa planilha
      ctx.fillStyle = alfa(cor.texto, 1);
      ctx.font = `600 ${estreita ? 8 : 10.5}px ${fonte}`;
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      for (let i = 0; i < 12; i++) {
        ctx.fillText(String.fromCharCode(65 + i), tab.x + tab.cab + tab.cw * (i + 0.5), tab.y + tab.cab / 2 - 1);
        ctx.fillText(String(i + 1), tab.x + tab.cab / 2 - 1, tab.y + tab.cab + tab.ch * (i + 0.5));
      }
      ctx.globalAlpha = 1;
    }
    if (mostraArquivos > 0.01) {
      ctx.globalAlpha = mostraArquivos;
      fs.forEach((f, i) => {
        const dobra = f.l * 0.2;
        ctx.beginPath(); // folha com a ponta dobrada
        ctx.moveTo(f.x + 10, f.y); ctx.lineTo(f.x + f.l - dobra, f.y); ctx.lineTo(f.x + f.l, f.y + dobra);
        ctx.lineTo(f.x + f.l, f.y + f.alt - 10); ctx.quadraticCurveTo(f.x + f.l, f.y + f.alt, f.x + f.l - 10, f.y + f.alt);
        ctx.lineTo(f.x + 10, f.y + f.alt); ctx.quadraticCurveTo(f.x, f.y + f.alt, f.x, f.y + f.alt - 10);
        ctx.lineTo(f.x, f.y + 10); ctx.quadraticCurveTo(f.x, f.y, f.x + 10, f.y);
        ctx.closePath();
        ctx.fillStyle = alfa(cor.folha, 1); ctx.fill();
        ctx.lineWidth = 1; ctx.strokeStyle = alfa(cor.fio, 1); ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(f.x + f.l - dobra, f.y); ctx.lineTo(f.x + f.l - dobra, f.y + dobra); ctx.lineTo(f.x + f.l, f.y + dobra);
        ctx.closePath();
        ctx.fillStyle = alfa(cor.fio, 1); ctx.fill();
        ctx.fillStyle = alfa(cor.texto, 1);
        ctx.font = `700 ${Math.max(11, f.l * 0.115)}px ${fonte}`;
        ctx.textAlign = "left"; ctx.textBaseline = "middle";
        ctx.fillText(ROTULOS[i], f.x + f.l * 0.1, f.y + f.cab * 0.54);
      });
      ctx.globalAlpha = 1;
    }
  }

  // bolinha clara com contorno da cor da linha: aparece sobre o mapa vazio, o cheio e o fundo
  function ponto(p, r, forca) {
    ctx.beginPath();
    ctx.arc(p[0], p[1], r, 0, 6.2832);
    ctx.fillStyle = alfa(cor.luz, forca); ctx.fill();
    ctx.strokeStyle = alfa(cor.anel, forca); ctx.stroke();
  }
  // linha de cada fonte ate o mapa; na etapa 2 os pacotes correm por ela
  function desenhaLigacoes() {
    const surge = trecho(etapa, 0.62, 1), some = 1 - trecho(etapa, 2, 2.25);
    if (surge <= 0 || some <= 0) return;
    ctx.lineWidth = 1.5;
    ctx.lineCap = "round";
    alvos.forEach((a, j) => {
      const bx = sx[a.peca], by = sy[a.peca];
      const mx = (a.x + bx) / 2, my = (a.y + by) / 2 - Math.hypot(bx - a.x, by - a.y) * 0.22;
      const em = (t) => {
        const q = 1 - t;
        return [q * q * a.x + 2 * q * t * mx + t * t * bx, q * q * a.y + 2 * q * t * my + t * t * by];
      };
      const ate = limita(surge * 1.5 - j * 0.07);
      if (ate <= 0) return;
      ctx.strokeStyle = alfa(cor.anel, 0.75 * some);
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      const passo = Math.max(2, Math.round(26 * ate));
      for (let k = 1; k <= passo; k++) { const p = em((k / passo) * ate); ctx.lineTo(p[0], p[1]); }
      ctx.stroke();
      const ponta = em(ate);
      ponto(ponta, 3.4, some);
      if (etapa > 1.02) {
        const anda = trecho(etapa, 1.02, 1.12) * some;
        for (let k = 0; k < 3; k++) ponto(em(((etapa * 3.1 + tempo * 0.28 + j * 0.37 + k / 3) % 1 + 1) % 1), 2.8, anda);
      }
    });
  }

  // ---------- o que acompanha a cena fora do canvas ----------
  function mostraDica(m) {
    if (!dica) return;
    const mostra = m >= 0 && rato.dentro && (etapa < 0.3 || etapa > 0.85) && etapa < 3.2; // atras da frase o mapa e so fundo
    if (m !== sobre) {
      sobre = mostra ? m : -1;
      if (mostra) { dica.firstElementChild.textContent = nomes[m]; dica.lastElementChild.textContent = codigos[m]; }
    }
    dica.classList.toggle("visivel", mostra);
    if (mostra) dica.style.transform = `translate(${Math.round(limita(rato.x + 18, 0, W - 190))}px, ${Math.round(limita(rato.y - 58, topo, H - 60))}px)`;
    cena.classList.toggle("no-mapa", mostra);
  }

  let passoAtivo = -1;
  function moveDom(quieto) {
    // camadas da abertura em velocidades diferentes (rolagem) e profundidades diferentes (ponteiro)
    if (rolado < H * 1.2) {
      for (const k of camadas) {
        const y = quieto ? 0 : -rolado * k.prof, x = quieto ? 0 : -giro.y * 90 * k.prof;
        k.no.style.transform = `translate3d(${Math.round(x)}px, ${Math.round(y)}px, 0)`;
      }
    }
    if (caixaFontes) caixaFontes.classList.toggle("visivel", etapa > 0.72 && etapa < 2.12);
    if (trilho) trilho.style.transform = `scaleY(${limita((etapa - 1) / 3).toFixed(4)})`;
    const ativo = etapa < 0.75 ? -1 : Math.round(etapa) - 1;
    if (ativo !== passoAtivo) {
      passoAtivo = ativo;
      passos.forEach((p, i) => p.classList.toggle("ativo", i === ativo));
    }
  }

  // maquina fraca: se desenhar custa caro por muitos quadros seguidos, diminui a nitidez
  function ajustaNitidez(ms, dt) {
    gasto += Math.max(ms, dt * 1000 > 34 ? 18 : 0);
    if (++medidos < 45) return;
    if (gasto / medidos > 15 && qualidade > 0.55) { qualidade *= 0.78; mede(); }
    gasto = medidos = 0;
  }

  // ---------- de onde vem o movimento ----------
  addEventListener("scroll", () => { if (visivel) rola(); }, { passive: true });
  if (matchMedia("(hover: hover) and (pointer: fine)").matches) {
    cena.addEventListener("pointermove", (e) => {
      const caixa = palco.getBoundingClientRect();
      rato.x = e.clientX - caixa.left;
      rato.y = e.clientY - caixa.top;
      // em cima de um cartao de vidro o mapa nao reage
      const dentro = !e.target.closest(".vidro, a, button");
      if (dentro && !rato.dentro) { rato.vx = rato.x; rato.vy = rato.y; }
      rato.dentro = dentro;
      acorda();
    });
    cena.addEventListener("pointerleave", () => { rato.dentro = false; acorda(); });
  }
  poucoMovimento.addEventListener("change", rola);
  new MutationObserver(() => { leCores(); pede(); }).observe(document.documentElement, { attributeFilter: ["data-tema"] });
  new ResizeObserver(() => mede()).observe(palco);
  new IntersectionObserver(([v]) => {
    visivel = v.isIntersecting;
    if (visivel) { mede(); acorda(); }
  }).observe(cena);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { dormindo = !quadro || dormindo; pede(); } });
  escuta("leve", () => { leve = true; mede(); });

  // dados vivos (avisados pelo app.js)
  escuta("resumo", (r) => {
    const antesColetava = coletando;
    coletando = r.agora.length > 0;
    if (coletando || antesColetava) pede();
  });
  escuta("fontes", (lista) => {
    const ativas = lista.filter((s) => s.is_ativa).map((s) => s.sigla);
    if (ativas.join() === fontes.join()) return;
    fontes = ativas;
    if (W && n) { poeFontes(); pede(); }
  });

  // ---------- carga ----------
  leCores();
  fetch(tela.dataset.mapa).then((r) => (r.ok ? r.json() : Promise.reject(new Error(r.status)))).then((d) => {
    ({ nomes, codigos, tons, aneis, raio } = d);
    n = d.hex.length / 3;
    px = new Float32Array(n); py = new Float32Array(n); dono = new Uint8Array(n);
    sx = new Float32Array(n); sy = new Float32Array(n); distBelem = new Float32Array(n);
    const soma = nomes.map(() => [0, 0, 0]);
    for (let i = 0; i < n; i++) {
      const col = d.hex[i * 3], lin = d.hex[i * 3 + 1], m = d.hex[i * 3 + 2];
      px[i] = d.x0 + raio * Math.sqrt(3) * (col + 0.5 * (lin & 1));
      py[i] = d.y0 + raio * 1.5 * lin;
      dono[i] = m;
      soma[m][0] += px[i]; soma[m][1] += py[i]; soma[m][2]++;
    }
    centroDe = soma.map(([x, y, q]) => [x / q, y / q]);
    const belem = centroDe[Math.max(0, nomes.indexOf("Belém"))];
    let longe = 1;
    for (let i = 0; i < n; i++) { distBelem[i] = Math.hypot(px[i] - belem[0], py[i] - belem[1]); longe = Math.max(longe, distBelem[i]); }
    for (let i = 0; i < n; i++) distBelem[i] /= longe;
    cena.classList.add("com-mapa");
    // a abertura do mapa acontece uma vez por visita; depois ele ja aparece pronto
    try { if (sessionStorage.getItem("aberturaVista")) abre = 1; sessionStorage.setItem("aberturaVista", "1"); } catch (e) { /* sem armazenamento: abre sempre */ }
    mede();
    acorda();
  }).catch(() => cena.classList.add("sem-mapa")); // a pagina continua inteira sem o desenho
  if (document.fonts) document.fonts.ready.then(() => pede());
})();
