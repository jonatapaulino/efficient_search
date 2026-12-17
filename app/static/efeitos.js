/* Efeitos gerais do painel, sem biblioteca:
     modo leve   computador sem placa de video nao acompanha desfoque e sombra larga. Se a tela
                 engasga enquanto a pagina rola ou o ponteiro anda, os enfeites pesados saem
     luz         nas grades com data-luz a borda acende perto do ponteiro, inclusive a dos
                 blocos vizinhos (aqui so se grava a posicao; o desenho esta no style.css)
     inclinacao  o bloco sob o ponteiro se inclina em 3D, com mola
   Luz e inclinacao so com mouse. Quem pede menos movimento ao sistema fica com a luz. */
(() => {
  "use strict";
  const raiz = document.documentElement;

  // ---------- modo leve ----------
  // dez quadros com o do meio acima de 45 ms (menos de 22 por segundo), duas vezes seguidas: nao foi
  // um soluco. Vale ate a aba fechar; o index.html poe a classe de volta antes de pintar a pagina
  const QUADROS = 10, LENTO = 45;
  let tempos = [], anterior = 0, contando = 0, lentas = 0;
  function conta(agora) {
    contando = 0;
    if (anterior) tempos.push(agora - anterior);
    anterior = agora;
    if (tempos.length < QUADROS) return vigia();
    lentas = tempos.sort((a, b) => a - b)[QUADROS / 2] > LENTO ? lentas + 1 : 0;
    tempos = [];
    anterior = 0;
    if (lentas < 2) return;
    raiz.classList.add("leve");
    try { sessionStorage.setItem("leve", "1"); } catch (e) { /* sem armazenamento: mede de novo na proxima */ }
    removeEventListener("scroll", vigia);
    removeEventListener("pointermove", vigia);
    avisa("leve");
  }
  function vigia() {
    if (!contando && !document.hidden) contando = requestAnimationFrame(conta);
  }
  if (!raiz.classList.contains("leve")) {
    addEventListener("scroll", vigia, { passive: true });
    addEventListener("pointermove", vigia, { passive: true });
  }

  // ---------- luz e inclinacao ----------
  if (!matchMedia("(hover: hover) and (pointer: fine)").matches) return;
  const menos = matchMedia("(prefers-reduced-motion: reduce)");
  const ALCANCE = 240; // ate onde a luz chega, em px (o raio dela no style.css)
  // mola: guarda a velocidade, entao trocar de bloco no meio do movimento nao da tranco
  const RIGIDEZ = 190, FREIO = 23;

  document.querySelectorAll("[data-luz]").forEach((grade) => {
    let blocos = [];
    let x = 0, y = 0, dentro = false, quadro = 0, antes = 0;

    // offset* nao conta a inclinacao: a area de cada bloco fica parada e a borda nao treme
    function mede() {
      const antigos = new Map(blocos.map((b) => [b.no, b]));
      blocos = [...grade.children].map((no) => ({
        ...(antigos.get(no) || { no, rx: 0, ry: 0, vx: 0, vy: 0, luz: 0 }),
        esq: no.offsetLeft, topo: no.offsetTop, l: no.offsetWidth, a: no.offsetHeight,
      }));
    }
    function pede() {
      if (!quadro) { antes = performance.now() - 16; quadro = requestAnimationFrame(anda); }
    }
    function anda(agora) {
      quadro = 0;
      const dt = Math.min(0.25, Math.max(0.001, (agora - antes) / 1000));
      antes = agora;
      let mexendo = false;
      for (const b of blocos) {
        const bx = x - b.esq, by = y - b.topo;
        const longe = Math.hypot(Math.max(-bx, 0, bx - b.l), Math.max(-by, 0, by - b.a));
        if (luz(b, dentro && longe < ALCANCE, bx, by, dt)) mexendo = true;
        if (inclina(b, dentro && !longe && !menos.matches, bx, by, dt)) mexendo = true;
      }
      if (mexendo) quadro = requestAnimationFrame(anda);
    }
    // acende e apaga aos poucos; bloco fora do alcance nao custa nada
    function luz(b, perto, bx, by, dt) {
      if (!perto && !b.luz) return false;
      if (perto) {
        b.no.style.setProperty("--x", `${Math.round(bx)}px`);
        b.no.style.setProperty("--y", `${Math.round(by)}px`);
      }
      const alvo = perto ? 1 : 0;
      b.luz += (alvo - b.luz) * (menos.matches ? 1 : 1 - Math.exp(-dt / 0.11));
      if (Math.abs(alvo - b.luz) < 0.01) b.luz = alvo;
      b.no.style.setProperty("--forca", b.luz.toFixed(3));
      return b.luz !== alvo;
    }
    function inclina(b, sobre, bx, by, dt) {
      if (!sobre && !b.rx && !b.ry && !b.vx && !b.vy) return false;
      const max = Math.min(4, Math.max(1.2, 1050 / b.l)); // bloco largo inclina menos
      const alvoY = sobre ? (bx / b.l - 0.5) * 2 * max : 0;
      const alvoX = sobre ? -(by / b.a - 0.5) * 2 * max : 0;
      for (let resta = dt; resta > 0; resta -= 0.016) { // passos curtos: quadro lento nao faz a mola explodir
        const h = Math.min(0.016, resta);
        b.vx += ((alvoX - b.rx) * RIGIDEZ - b.vx * FREIO) * h;
        b.vy += ((alvoY - b.ry) * RIGIDEZ - b.vy * FREIO) * h;
        b.rx += b.vx * h;
        b.ry += b.vy * h;
      }
      const parou = Math.abs(alvoX - b.rx) + Math.abs(alvoY - b.ry) < 0.012 && Math.abs(b.vx) + Math.abs(b.vy) < 0.06;
      if (parou) { b.rx = alvoX; b.ry = alvoY; b.vx = b.vy = 0; }
      // parado no lugar: sem transform nenhum, o texto volta a ficar nitido
      b.no.style.transform = b.rx || b.ry ? `perspective(1000px) rotateX(${b.rx.toFixed(3)}deg) rotateY(${b.ry.toFixed(3)}deg)` : "";
      return !parou;
    }
    grade.addEventListener("pointermove", (e) => {
      if (raiz.classList.contains("leve")) return;
      if (!dentro) { mede(); dentro = true; }
      const caixa = grade.getBoundingClientRect();
      x = e.clientX - caixa.left;
      y = e.clientY - caixa.top;
      pede();
    });
    const sai = () => { if (dentro) { dentro = false; pede(); } };
    grade.addEventListener("pointerleave", sai);
    escuta("leve", sai);
    new ResizeObserver(() => { if (dentro) mede(); }).observe(grade);
  });
})();
