"""Arquivos do painel (app/static): o que o app.js procura existe na pagina, todo
icone usado tem desenho, nada vem de fora do servidor e a fonte sai com o tipo certo."""
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app

ESTATICO = Path(__file__).resolve().parent.parent / "app" / "static"
falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


html = (ESTATICO / "index.html").read_text(encoding="utf-8")
js = (ESTATICO / "app.js").read_text(encoding="utf-8")
css = (ESTATICO / "style.css").read_text(encoding="utf-8")
sem_comentario = re.sub(r"<!--.*?-->", "", html, flags=re.S)

# ---------- o que o app.js procura existe na pagina ----------
ids_html = re.findall(r'\sid="([A-Za-z0-9_-]+)"', sem_comentario)
ids_do_js = set(re.findall(r'\bid="([A-Za-z0-9_-]+)"', js))  # criados pelo proprio app.js
procurados = set(re.findall(r'\$\("([A-Za-z0-9_-]+)"\)', js)) | set(re.findall(r'getElementById\("([A-Za-z0-9_-]+)"\)', js))
faltam = sorted(procurados - set(ids_html) - ids_do_js)
check(len(procurados) > 100 and not faltam,
      f"todo id que o app.js procura existe no index.html ({len(procurados)} ids; faltam: {faltam})")
repetidos = sorted({i for i in ids_html if ids_html.count(i) > 1})
check(not repetidos, f"nenhum id repetido na pagina ({repetidos})")

# o formulario da fonte de dados: os campos que a API recebe tem de estar na pagina
campos = ["col-catalogo", "col-catalogo-info", "col-sigla", "col-modo", "col-url", "col-caminho", "col-max", "col-ini",
          "col-passo", "col-cabecalho-linha", "col-render", "col-variaveis", "col-filtro", "col-corpo", "col-cab",
          "col-testar", "col-salvar", "col-preview"]
check(all(c in ids_html for c in campos), f"campos da fonte de dados presentes ({[c for c in campos if c not in ids_html]})")
modos = re.search(r'<select id="col-modo".*?</select>', sem_comentario, flags=re.S)
valores = re.findall(r'<option value="([a-z_]+)"', modos.group(0)) if modos else []
check(sorted(valores) == ["arquivo", "arquivos", "json", "planilha", "tabela_html"], f"os cinco tipos de leitura estao no seletor ({valores})")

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
perdidos = sorted(u for u in locais if not (ESTATICO / u).is_file())
check(len(locais) >= 4 and not perdidos, f"todo arquivo citado existe em app/static ({len(locais)} citados; faltam: {perdidos})")
check((ESTATICO / "fonts" / "OFL.txt").is_file(), "a licenca da fonte (OFL) acompanha os arquivos")

# ---------- quem prefere menos movimento ----------
check("prefers-reduced-motion" in css, "o estilo respeita prefers-reduced-motion")

# ---------- servidor ----------
cli = TestClient(app, base_url="http://localhost:8000")
r = cli.get("/ui/")
check(r.status_code == 200 and "text/html" in r.headers.get("content-type", ""), f"/ui/ entrega a pagina ({r.status_code})")
for nome in sorted(p.name for p in (ESTATICO / "fonts").glob("*.woff2")):
    r = cli.get(f"/ui/fonts/{nome}")
    check(r.status_code == 200 and r.headers.get("content-type") == "font/woff2" and r.content[:4] == b"wOF2",
          f"{nome}: sai como font/woff2 ({r.status_code} {r.headers.get('content-type')})")
for nome in ("style.css", "app.js"):
    r = cli.get(f"/ui/{nome}")
    check(r.status_code == 200 and len(r.content) > 10_000, f"/ui/{nome} entregue ({r.status_code}, {len(r.content)} bytes)")

print("\nRESULTADO:", "tudo OK" if falhas == 0 else f"{falhas} falha(s)")
raise SystemExit(1 if falhas else 0)
