"""Arquivos do painel (app/static): o que os scripts procuram existe na pagina, todo
icone usado tem desenho, nada vem de fora do servidor, a fonte sai com o tipo certo e a
abertura tem o mapa completo (144 municipios) e as cores dela nos dois temas."""
import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.municipios_pa import MUNICIPIOS_PA

ESTATICO = Path(__file__).resolve().parent.parent / "app" / "static"
falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


html = (ESTATICO / "index.html").read_text(encoding="utf-8")
scripts = {p.name: p.read_text(encoding="utf-8") for p in sorted(ESTATICO.glob("*.js"))}
estilos = {p.name: p.read_text(encoding="utf-8") for p in sorted(ESTATICO.glob("*.css"))}
js, css = "\n".join(scripts.values()), "\n".join(estilos.values())
sem_comentario = re.sub(r"<!--.*?-->", "", html, flags=re.S)

# ---------- o que os scripts procuram existe na pagina ----------
ids_html = re.findall(r'\sid="([A-Za-z0-9_-]+)"', sem_comentario)
ids_do_js = set(re.findall(r'\bid="([A-Za-z0-9_-]+)"', js))  # criados pelos proprios scripts
procurados = set(re.findall(r'(?:\$|\bel|getElementById)\("([A-Za-z0-9_-]+)"\)', js))
faltam = sorted(procurados - set(ids_html) - ids_do_js)
check(len(procurados) > 130 and not faltam,
      f"todo id que os scripts procuram existe no index.html ({len(procurados)} ids; faltam: {faltam})")
repetidos = sorted({i for i in ids_html if ids_html.count(i) > 1})
check(not repetidos, f"nenhum id repetido na pagina ({repetidos})")
telas = set(re.findall(r'data-view="([a-z]+)"', sem_comentario))
destinos = set(re.findall(r'data-ir="([a-z]+)"', sem_comentario + js))
check(len(telas) == 8 and destinos == telas, f"todo botao de navegacao leva a uma secao que existe ({sorted(destinos ^ telas)})")
carregados = set(re.findall(r'<(?:script|link)\b[^>]*?\b(?:src|href)="([^"#?:]+\.(?:js|css))', sem_comentario))
check(carregados == set(scripts) | set(estilos), f"todo script e estilo da pasta e carregado pela pagina ({sorted(carregados ^ (set(scripts) | set(estilos)))})")

# o formulario da fonte de dados: os campos que a API recebe tem de estar na pagina
campos = ["col-catalogo", "col-catalogo-info", "col-sigla", "col-modo", "col-url", "col-caminho", "col-max", "col-ini",
          "col-passo", "col-cabecalho-linha", "col-render", "col-variaveis", "col-filtro", "col-corpo", "col-cab",
          "col-testar", "col-salvar", "col-preview"]
check(all(c in ids_html for c in campos), f"campos da fonte de dados presentes ({[c for c in campos if c not in ids_html]})")
modos = re.search(r'<select id="col-modo".*?</select>', sem_comentario, flags=re.S)
valores = re.findall(r'<option value="([a-z_]+)"', modos.group(0)) if modos else []
check(sorted(valores) == ["arquivo", "arquivos", "json", "planilha", "tabela_html"], f"os cinco tipos de leitura estao no seletor ({valores})")

# o corretor de alguns navegadores manda o texto digitado para a internet: campo de codigo, usuario e token fica fora dele
segredos = ["col-cab", "col-corpo", "col-url", "aviso-user", "drive-token"]
com_corretor = [c for c in segredos if not re.search(rf'<(?:input|textarea)\b[^>]*\bid="{c}"[^>]*\bspellcheck="false"', sem_comentario)]
check(not com_corretor, f"campos de codigo, usuario e token fora do corretor ortografico ({com_corretor})")

# ---------- icones ----------
desenhos = set(re.findall(r'<symbol id="(i-[a-z0-9-]+)"', sem_comentario))
usados = set(re.findall(r'<use href="#(i-[a-z0-9-]+)"', sem_comentario + js))
chamadas = " ".join(re.findall(r"\bico\(([^)]*)\)", js))
chamadas = re.sub(r'[!=]==?\s*"[^"]*"', "", chamadas)  # o texto de uma comparacao nao e nome de icone
usados |= {"i-" + n for n in re.findall(r'"([a-z0-9-]+)"', chamadas)}
sem_desenho = sorted(usados - desenhos)
check(len(desenhos) > 20 and not sem_desenho, f"todo icone usado tem desenho ({len(usados)} usados, {len(desenhos)} desenhados; sem desenho: {sem_desenho})")

# ---------- nada vem de fora (o painel funciona sem internet) ----------
de_fora = re.findall(r'<(?:link|script|img|source|iframe|use)\b[^>]*?\b(?:src|href)="((?:https?:)?//[^"]+)"', sem_comentario)
enderecos_css = [u for u in re.findall(r'url\(\s*["\']?([^)"\']+)', css) if not u.startswith("data:")]
de_fora += [u for u in enderecos_css if re.match(r"(?:https?:)?//", u)]
check(not de_fora and "@import" not in css, f"pagina e estilo nao buscam nada em outro site ({de_fora[:3]})")
locais = set(enderecos_css)
locais |= {u for u in re.findall(r'<(?:link|script)\b[^>]*?\b(?:src|href)="([^"#?]+)', sem_comentario) if not u.startswith("data:")}
locais |= set(re.findall(r'\bdata-mapa="([^"?]+)', sem_comentario))
perdidos = sorted(u for u in locais if not (ESTATICO / u).is_file())
check(len(locais) >= 4 and not perdidos, f"todo arquivo citado existe em app/static ({len(locais)} citados; faltam: {perdidos})")
check((ESTATICO / "fonts" / "OFL.txt").is_file(), "a licenca da fonte (OFL) acompanha os arquivos")

# ---------- quem prefere menos movimento ----------
sem_respeito = [n for n, texto in {**scripts, **estilos}.items() if "prefers-reduced-motion" not in texto]
check(not sem_respeito, f"todo script e estilo respeita prefers-reduced-motion ({sem_respeito})")

# ---------- abertura: mapa do Para ----------
mapa = json.loads((ESTATICO / "mapa-para.json").read_text(encoding="utf-8"))
donos = mapa["hex"][2::3]
check(dict(zip(map(int, mapa["codigos"]), mapa["nomes"])) == dict(MUNICIPIOS_PA) and len(MUNICIPIOS_PA) == 144,
      f"o mapa tem os 144 municipios do Para, com o nome e o codigo do IBGE ({len(mapa['codigos'])})")
check(len(mapa["hex"]) % 3 == 0 and set(donos) == set(range(144)),
      f"todo municipio tem pelo menos um hexagono ({len(donos)} hexagonos, {len(set(donos))} municipios)")
check(len(mapa["tons"]) == 144 and set(mapa["tons"]) <= set(range(5)) and "IBGE" in mapa["fonte"], "cada municipio tem um dos cinco tons e a fonte esta citada")
# o cena.js le estas cores do estilo e so entende #rrggbb; tem de haver um valor para cada tema
cores = {"claro": css.split(':root[data-tema="escuro"] {')[0], "escuro": css.split(':root[data-tema="escuro"] {')[1].split("\n}")[0]}
nomes = [f"tom-{i}" for i in range(1, 6)] + ["vazio", "luz", "anel", "folha", "fio", "texto"]
ruins = [f"{tema}: {n}" for tema, bloco in cores.items() for n in nomes if len(re.findall(rf"--cena-{n}: #[0-9a-f]{{6}};", bloco)) != 1]
check(not ruins, f"as cores do mapa estao definidas nos dois temas ({ruins})")

# ---------- servidor ----------
cli = TestClient(app, base_url="http://localhost:8000")
r = cli.get("/ui/")
check(r.status_code == 200 and "text/html" in r.headers.get("content-type", ""), f"/ui/ entrega a pagina ({r.status_code})")
for nome in sorted(p.name for p in (ESTATICO / "fonts").glob("*.woff2")):
    r = cli.get(f"/ui/fonts/{nome}")
    check(r.status_code == 200 and r.headers.get("content-type") == "font/woff2" and r.content[:4] == b"wOF2",
          f"{nome}: sai como font/woff2 ({r.status_code} {r.headers.get('content-type')})")
for nome, tipo in [*((n, "javascript") for n in scripts), *((n, "text/css") for n in estilos), ("mapa-para.json", "application/json")]:
    r = cli.get(f"/ui/{nome}")
    check(r.status_code == 200 and len(r.content) > 2_000 and tipo in r.headers.get("content-type", ""),
          f"/ui/{nome} entregue ({r.status_code}, {len(r.content)} bytes, {r.headers.get('content-type')})")

print("\nRESULTADO:", "tudo OK" if falhas == 0 else f"{falhas} falha(s)")
raise SystemExit(1 if falhas else 0)
