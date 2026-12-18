"""Recursos da coleta generica: variaveis no endereco, paginacao por {offset},
pedido por POST, filtro de linhas, caminho com '*', modo "planilha" (arquivo
de dados) e modo "arquivo" (guardar como veio) — do pedido ate o arquivo
gravado. Um servidor local faz o papel dos sites."""
import csv
import http.server
import io
import json
import threading
import uuid
import zipfile
from urllib.parse import parse_qs, urlparse

import httpx
import openpyxl
from pydantic import ValidationError
from sqlalchemy import select

from app import catalogo_bases, coleta, config, routers, storage, tasks
from app.database import SessionLocal, init_db
from app.models import Documento, DownloadStatus, JobPending, JobStatus, ScrapingJob, Secretaria
from app.municipios_pa import MUNICIPIOS_PA

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


def erro_de(fn):
    try:
        fn()
    except Exception as e:  # o teste quer o erro
        return e
    return None


def invalida(**cfg) -> str:
    """Mensagem de erro de uma configuracao recusada ('' se foi aceita)."""
    try:
        coleta.ColetaConfig(**cfg)
    except ValidationError as e:
        return "; ".join(x["msg"] for x in e.errors())
    return ""


# ---------- 1. variaveis ----------
v = coleta.le_variaveis("ano = 2023..2025\n# comentario\n\nuf = PA, AM ,AP\nvolta = 3..1")
check([x.nome for x in v] == ["ano", "uf", "volta"], "variaveis: uma por linha, comentario e linha vazia ignorados")
check([a for a, _ in v[0].valores] == ["2023", "2024", "2025"], "intervalo 2023..2025")
check([a for a, _ in v[1].valores] == ["PA", "AM", "AP"], "lista separada por virgula (espacos saem)")
check([a for a, _ in v[2].valores] == ["3", "2", "1"], "intervalo decrescente")
m7 = coleta.le_variaveis("mun = municipios-pa")[0].valores
m6 = coleta.le_variaveis("mun = municipios-pa-6")[0].valores
check(len(MUNICIPIOS_PA) == 144 and len({c for c, _ in MUNICIPIOS_PA}) == 144, "tabela: 144 municipios, sem repetir")
check(len(m7) == 144 and ("1501402", "Belém") in m7 and all(len(c) == 7 and c.startswith("15") for c, _ in m7),
      "municipios-pa: 144 codigos de 7 digitos, com o nome")
check(len(m6) == 144 and ("150140", "Belém") in m6 and len({c for c, _ in m6}) == 144,
      "municipios-pa-6: 144 codigos de 6 digitos, sem repetir")

U = "https://dados.exemplo.invalid/api/{mun}/{ano}"
for texto, trecho in (
    ("ano 2020", "mal escrita"), ("ano =", "mal escrita"), ("Ano = 1", "inválido"), ("1ano = 1", "inválido"),
    ("page = 1", "reservados"), ("offset = 1", "reservados"), ("ano = 1\nano = 2", "duas vezes"),
    ("ano = ,", "sem valores"), ("ano = 1..99999", "grande demais"),
):
    m = invalida(url="https://x.exemplo.invalid/{ano}", variaveis=texto)
    check(trecho in m, f"variavel recusada ({texto!r}): {m[:70]}")
check("não é usada" in invalida(url="https://x.exemplo.invalid/a", variaveis="ano = 2020"),
      "variavel declarada e nao usada no endereco: erro (nao faz pedidos repetidos calado)")
check(invalida(url="https://x.exemplo.invalid/a", corpo='{"a": {ano}}', variaveis="ano = 2020") == "",
      "variavel usada so no corpo do pedido: aceita")
m = invalida(url="https://x.exemplo.invalid/{a}/{b}", variaveis="a = municipios-pa\nb = 1..14")
check("2016 pedidos" in m and "COLETA_MAX_COMBINACOES" in m, f"combinacoes acima do limite: recusa ({m[:80]})")
check(invalida(url="https://x.exemplo.invalid/{a}/{b}", variaveis="a = municipios-pa\nb = 1..13") == "",
      "144 x 13 = 1872 combinacoes: dentro do limite")
for url in ("https://{h}/x", "https://api.exemplo.invalid{x}/a", "https://{u}api.exemplo.invalid/a"):
    check("nome do site" in invalida(url=url, variaveis="h = a\nx = b\nu = c"), f"marcador no nome do site e recusado: {url}")
check("tamanho da página" in invalida(url="https://x.exemplo.invalid/a?s={offset}"), "{offset} sem tamanho da pagina: erro")
check(invalida(url="https://x.exemplo.invalid/a?s={offset}", passo=100) == "", "{offset} com tamanho da pagina: aceita")
check("não pagina" in invalida(url="https://x.exemplo.invalid/a{page}.zip", modo="arquivo"), "modo arquivo nao pagina")
check("POST" in invalida(url="https://x.exemplo.invalid/a.zip", modo="arquivo", corpo="a=1"), "modo arquivo nao aceita corpo")
check("filtro" in invalida(url="https://x.exemplo.invalid/a.zip", modo="arquivo", filtro="a = 1"), "modo arquivo nao filtra")
check("JavaScript" in invalida(url="https://x.exemplo.invalid/a", modo="tabela_html", renderizar=True, corpo="a=1"),
      "pagina com JavaScript nao envia corpo")
check(coleta.ColetaConfig(**json.loads('{"url": "https://x.exemplo.invalid/a?p={page}", "modo": "json", "max_paginas": 3}'))
      .passo == 0, "configuracao antiga (sem os campos novos) continua valendo")

c = coleta.ColetaConfig(url=U, variaveis="mun = municipios-pa-6\nano = 2024, 2025")
combos = coleta.combinacoes(c)
check(len(combos) == 288 and combos[0]["valores"] == {"mun": "150010", "ano": "2024"}
      and combos[0]["colunas"] == {"mun": "150010", "mun_nome": "Abaetetuba", "ano": "2024"},
      "combinacoes: produto das variaveis; municipio ganha a coluna do nome")
check(coleta.primeiro_endereco(c) == "https://dados.exemplo.invalid/api/150010/2024", "primeiro endereco montado")
todos = coleta.primeiro_endereco(coleta.ColetaConfig(url="https://d.exemplo.invalid/s/{todos-municipios-pa-6}"))
check(todos.count(",") == 143 and "150140" in todos and "{" not in todos, "{todos-municipios-pa-6}: os 144 codigos num endereco so")
check(len(coleta.primeiro_endereco(coleta.ColetaConfig(url="https://d.exemplo.invalid/s/{todos-municipios-pa}"))
          .rsplit("/", 1)[1].split(",")[0]) == 7, "{todos-municipios-pa}: codigos de 7 digitos")

# ---------- 2. filtro ----------
LINHAS = [{"UF": "PA", "Município": "Belém", "n": 10, "obs": ""}, {"UF": "pa", "Município": "Santarém", "n": 2, "obs": "x"},
          {"UF": "AM", "Município": "Manaus", "n": 7.0, "obs": None}, {"UF": "AP", "Município": "Macapá", "n": 10}]


def filtra(texto: str) -> list[str]:
    return [r["Município"] for r in coleta._Filtro(texto).aplica(iter(LINHAS))]


check(filtra("") == ["Belém", "Santarém", "Manaus", "Macapá"], "sem filtro: tudo passa")
check(filtra("UF = PA") == ["Belém", "Santarém"], "= sem diferenca de maiuscula")
check(filtra("uf = pa") == ["Belém", "Santarém"], "nome da coluna sem diferenca de maiuscula")
check(filtra("municipio = belem") == ["Belém"], "coluna e valor sem diferenca de acento")
check(filtra("UF = PA|AM") == ["Belém", "Santarém", "Manaus"], "a|b: um ou outro")
check(filtra("UF != PA") == ["Manaus", "Macapá"], "!= diferente")
check(filtra("Município ~ ma") == ["Manaus", "Macapá"], "~ contem")
check(filtra("Município !~ ma|be") == ["Santarém"], "!~ nao contem nenhum")
check(filtra("Município ^= sa|ma") == ["Santarém", "Manaus", "Macapá"], "^= comeca com")
check(filtra("n = 10") == ["Belém", "Macapá"] and filtra("n = 7") == ["Manaus"], "numero comparado como texto (7.0 = 7)")
check(filtra("UF = PA\nn != 2\n# comentario") == ["Belém"], "varias linhas: todas tem de valer")
check(filtra("obs =") == ["Belém", "Manaus", "Macapá"] and filtra("obs !=") == ["Santarém"],
      "valor vazio: celula vazia, nula ou ausente")
e = erro_de(lambda: filtra("Estado = PA"))
check(isinstance(e, ValueError) and "'Estado'" in str(e) and "UF, Município" in str(e),
      f"coluna que nao existe e erro, com as colunas que existem: {e}")
for texto in ("UF PA", "UF ~", "= PA"):
    check("Filtro" in invalida(url="https://x.exemplo.invalid/a", filtro=texto), f"filtro mal escrito recusado: {texto!r}")

# ---------- 3. caminho com * ----------
GEO = {"features": [{"type": "Feature", "geometry": {"coordinates": [[1, 2]]}, "properties": {"cod": 1, "nome": "A"}},
                    {"type": "Feature", "geometry": None, "properties": {"cod": 2, "nome": "B"}}]}
check(coleta.linhas_json(GEO, "features.*.properties") == [{"cod": 1, "nome": "A"}, {"cod": 2, "nome": "B"}],
      "features.*.properties: so os atributos, sem o prefixo nem a geometria")
check(list(coleta.linhas_json(GEO, "features")[0])[:2] == ["type", "geometry.coordinates"], "sem o *: como antes (achatado)")
check(coleta.linhas_json({"a": [{"b": [{"x": 1}, {"x": 2}]}, {"b": [{"x": 3}]}]}, "a.*.b") == [{"x": 1}, {"x": 2}, {"x": 3}],
      "* sobre listas dentro de listas: junta tudo")
e = erro_de(lambda: coleta.linhas_json(GEO, "features.*.atributos"))
check(isinstance(e, ValueError) and "atributos" in str(e), f"campo que nenhum item tem: erro ({e})")
e = erro_de(lambda: coleta.linhas_json(GEO, "features.0.*"))
check(isinstance(e, ValueError) and "lista" in str(e), "* onde nao ha lista: erro")
check(coleta.linhas_json({"content": None}, "content") == [], "campo nulo: sem registros (nao e erro)")
# lista achada sozinha: a pagina vazia depois da ultima nao vira "1 registro"
achado: list = []
check(coleta.linhas_json({"total": 9, "dados": {"itens": [{"a": 1}]}}, "", achado) == [{"a": 1}] and achado == [("dados", "itens")],
      f"lista achada sozinha: guarda onde estava ({achado})")
check(coleta.linhas_json({"total": 9, "dados": {"itens": []}}, "", achado) == [], "pagina seguinte vazia: nenhuma linha")
check(coleta.linhas_json({"total": 9, "dados": {"itens": []}}) == [{"total": 9, "dados.itens": "[]"}],
      "sem a memoria (resposta unica): 1 registro, como antes")
check(coleta.linhas_json({"outra": [{"b": 2}]}, "", achado) == [{"b": 2}] and achado == [("outra",)],
      "resposta com outra forma: procura de novo")


# ---------- 4. servidor local ----------
def planilha_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Resultado"
    for ln in (["Relatório"], ["UF", "cod", "valor"], ["PA", 150140, 1.5], ["RJ", 330455, 2.5], ["PA", 150010, 3.5]):
        ws.append(ln)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def zip_grande() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("base_2026.csv", b"uf;n\n" + b"".join(b"%s;%d\n" % (b"PA" if i % 3 else b"AM", i * 7919) for i in range(30_000)))
    return out.getvalue()


ZIP_GRANDE = zip_grande()
CSV_LATIN = "Relatório de teste;\n\nUF;Município;valor;\nPA;Belém;1,5;\nAM;Manaus;2;\nPA;Santarém;3;\n".encode("cp1252")
XLSX = planilha_xlsx()
pedidos: list[dict] = []
estado = {"versao": 1}


class Site(http.server.BaseHTTPRequestHandler):
    def _manda(self, corpo: bytes, tipo="application/json", status=200, extras=()):
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        for nome, valor in extras:
            self.send_header(nome, valor)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(corpo)

    def _json(self, obj, status=200):
        self._manda(json.dumps(obj).encode(), status=status)

    def _atende(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        tamanho = int(self.headers.get("Content-Length") or 0)
        corpo = self.rfile.read(tamanho).decode() if tamanho else ""
        pedidos.append({"metodo": self.command, "caminho": u.path, "q": q, "corpo": corpo,
                        "tipo": self.headers.get("Content-Type", ""), "chave": self.headers.get("X-Chave", "")})
        if u.path == "/pagina":  # 3 paginas de 2 itens; depois da ultima, 404
            n = int(q["p"])
            return self._json({"msg": "fim"}, 404) if n > 3 else self._json({"itens": [{"p": n, "i": i} for i in (1, 2)]})
        if u.path == "/offset":  # 7 itens; o site nunca devolve mais que `teto` por pedido
            ini, n, teto = int(q["start"]), int(q["count"]), int(q.get("teto", 1000))
            return self._json({"itens": [{"i": i} for i in range(7)][ini:ini + min(n, teto)]})
        if u.path.startswith("/mun/"):  # 150010 e 150020 tem dados; os outros, 404
            cod = u.path.rsplit("/", 1)[1]
            if cod in ("150010", "150020"):
                return self._json([{"indicador": "1.1", "valor": int(cod) % 100}])
            return self._json({"msg03": "sem dados homologados"}, 404)
        if u.path == "/eco":
            return self._json({"dados": {"lista": [{"metodo": self.command, "tipo": self.headers.get("Content-Type", ""),
                                                     "corpo": corpo}]}})
        if u.path == "/vazio204":
            return self._manda(b"", status=204)
        if u.path == "/dados.csv":
            return self._manda(CSV_LATIN, "text/csv")
        if u.path == "/planilha":
            return self._manda(XLSX, "application/octet-stream")
        if u.path == "/grande.zip":
            return self._manda(ZIP_GRANDE, "application/zip")
        if u.path == "/grande.csv":
            return self._manda(b"a;b\n" + b"".join(b"%d;x\n" % i for i in range(40_000)), "text/csv")
        if u.path == "/baixar":  # sem extensao no endereco: o nome vem do Content-Disposition
            conteudo = b"PK\x03\x04" + b"conteudo-v%d" % estado["versao"] + b"\x00" * 64
            return self._manda(conteudo, "application/octet-stream",
                               extras=[("Content-Disposition", 'attachment; filename="Mapa do Pará 2024.zip"')])
        if u.path == "/relatorio.php":
            return self._manda(b"%PDF-1.7 relatorio", "application/pdf")
        if u.path == "/texto":
            return self._manda(b"col1;col2\n1;2\n", "text/csv; charset=utf-8")
        if u.path == "/login":
            return self._manda(b"<!DOCTYPE html><html><body>Entre com sua senha</body></html>", "text/html")
        if u.path == "/nada":
            return self._manda(b"", "application/zip")
        self._json({"erro": "nao existe"}, 404)

    do_GET = do_POST = do_HEAD = _atende

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_port}"
config.DESTINOS_PERMITIDOS = "127.0.0.1"
config.DISCOVERY_DELAY_SECONDS = 0


def coleta_de(avisos=None, **cfg) -> list[dict]:
    return list(coleta.buscar_linhas(coleta.ColetaConfig(**cfg), avisos=avisos))


# paginacao por {page}: 404 depois da ultima pagina encerra, sem erro
r = coleta_de(url=f"{B}/pagina?p={{page}}", max_paginas=10, avisos=(av := []))
check(len(r) == 6 and av == [], f"{{page}}: 3 paginas e o 404 seguinte encerra a paginacao ({len(r)} linhas, avisos {av})")
e = erro_de(lambda: coleta_de(url=f"{B}/pagina?p={{page}}", pagina_inicial=9))
check(isinstance(e, httpx.HTTPStatusError), "404 logo na 1a pagina continua sendo erro")

# paginacao por {offset}
pedidos.clear()
r = coleta_de(url=f"{B}/offset?start={{offset}}&count=3", passo=3, max_paginas=10, avisos=(av := []))
check([x["i"] for x in r] == list(range(7)) and av == [], f"{{offset}}: 0, 3, 6 ate a pagina curta/vazia ({len(r)} linhas)")
check([p["q"]["start"] for p in pedidos] == ["0", "3", "6", "9"], f"deslocamentos pedidos: {[p['q']['start'] for p in pedidos]}")
e = erro_de(lambda: coleta_de(url=f"{B}/offset?start={{offset}}&count=5&teto=2", passo=5, max_paginas=10))
check(isinstance(e, ValueError) and "Diminua o tamanho da página para 2" in str(e),
      f"site que devolve menos que o tamanho informado e ainda tem dados: erro (nao perde linhas calado): {e}")
r = coleta_de(url=f"{B}/offset?start={{offset}}&count=5", passo=2, max_paginas=1, avisos=(av := []))
check(any("mais que o tamanho da página" in a for a in av), f"site que devolve mais que o tamanho informado: aviso ({av})")
r = coleta_de(url=f"{B}/offset?start={{offset}}&count=3", passo=3, max_paginas=2, avisos=(av := []))
check(len(r) == 6 and any("limite de 2 página" in a for a in av), "limite de paginas com a ultima cheia: aviso")
r = coleta_de(url=f"{B}/offset?start={{offset}}&count=3", passo=3, max_paginas=3, avisos=(av := []))
check(len(r) == 7 and av == [], f"limite de paginas com a ultima incompleta: acabou, sem aviso ({av})")

# variaveis: um pedido por valor, valor vira coluna, 404 fica de fora com aviso
r = coleta_de(url=f"{B}/mun/{{mun}}?ano={{ano}}", variaveis="mun = 150010, 150999, 150020\nano = 2025", avisos=(av := []))
check(r == [{"mun": "150010", "ano": "2025", "indicador": "1.1", "valor": 10},
            {"mun": "150020", "ano": "2025", "indicador": "1.1", "valor": 20}], f"variaveis viram colunas: {r}")
check(len(av) == 1 and "1 de 3 combinações" in av[0] and "404" in av[0], f"combinacao sem dados (404): aviso ({av})")
e = erro_de(lambda: coleta_de(url=f"{B}/mun/{{mun}}", variaveis="mun = 1, 2"))
check(isinstance(e, httpx.HTTPStatusError), "todas as combinacoes com 404: erro (o endereco esta errado)")
e = erro_de(lambda: coleta_de(url=f"{B}/mun/{{mun}}", variaveis="mun = 1"))
check(isinstance(e, httpx.HTTPStatusError), "uma combinacao so, com 404: erro")
r = coleta_de(url=f"{B}/mun/{{mun}}", variaveis="mun = municipios-pa-6", filtro="valor = 20", avisos=(av := []))
check(r == [{"mun": "150020", "mun_nome": "Acará", "indicador": "1.1", "valor": 20}] and "142 de 144" in av[0],
      f"144 municipios: nome na coluna <var>_nome, filtro aplicado, 142 sem dados no aviso ({r}, {av})")
r = coleta_de(url=f"{B}/mun/{{mun}}", variaveis="mun = 150010, 150020", filtro="mun = 150020")
check([x["mun"] for x in r] == ["150020"], "filtro pode usar a coluna da variavel")

# POST
r = coleta_de(url=f"{B}/eco", caminho="dados.lista", corpo='{"ano": {ano}, "pagina": {page}}', variaveis="ano = 2024, 2025")
check([x["metodo"] for x in r] == ["POST", "POST"] and r[0]["tipo"] == "application/json"
      and json.loads(r[1]["corpo"]) == {"ano": 2025, "pagina": 1},
      f"corpo preenchido: POST em JSON, com os marcadores trocados ({r[1]['corpo']})")
r = coleta_de(url=f"{B}/eco", corpo="uf=15&ano=2025")
check(r[0]["tipo"] == "application/x-www-form-urlencoded" and r[0]["corpo"] == "uf=15&ano=2025", "corpo de formulario")
r = coleta_de(url=f"{B}/eco", corpo="<a/>", cabecalhos="Content-Type: text/xml\nX-Chave: segredo")
check(r[0]["tipo"] == "text/xml" and pedidos[-1]["chave"] == "segredo", "Content-Type dos cabecalhos da fonte tem preferencia")
check(coleta_de(url=f"{B}/eco")[0]["metodo"] == "GET", "sem corpo: GET, como antes")
check(coleta_de(url=f"{B}/vazio204") == [], "resposta 204/sem conteudo: pagina vazia, sem erro")

# conexao que cai na abertura: tenta mais uma vez
original, quedas = coleta.http_client.get, [0]


def cai_uma_vez(cliente, url, limite=None):
    quedas[0] += 1
    if quedas[0] == 1:
        raise httpx.ConnectError("conexao derrubada")
    return original(cliente, url, limite)


coleta.http_client.get = cai_uma_vez
coleta.time.sleep = lambda s: None
try:
    check(len(coleta_de(url=f"{B}/eco")) == 1 and quedas[0] == 2, "conexao derrubada na abertura: repete uma vez e segue")
    quedas[0] = -5
    coleta.http_client.get = lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("fora do ar"))
    check(isinstance(erro_de(lambda: coleta_de(url=f"{B}/eco")), httpx.ConnectError), "site fora do ar: o erro sobe")
finally:
    coleta.http_client.get = original

# ---------- 5. modo planilha ----------
r = coleta_de(url=f"{B}/dados.csv", modo="planilha", linha_cabecalho=3, filtro="uf = pa")
check(r == [{"UF": "PA", "Município": "Belém", "valor": "1,5"}, {"UF": "PA", "Município": "Santarém", "valor": "3"}],
      f"CSV em Latin-1 com titulo antes do cabecalho, filtrado: {r}")
r = coleta_de(url=f"{B}/planilha", modo="planilha", linha_cabecalho=2, filtro="UF = PA", caminho="resultado")
check(r == [{"UF": "PA", "cod": 150140, "valor": 1.5}, {"UF": "PA", "cod": 150010, "valor": 3.5}], f"xlsx pela rede: {r}")
e = erro_de(lambda: coleta_de(url=f"{B}/login", modo="planilha"))
check(isinstance(e, ValueError) and "página (HTML)" in str(e), f"pagina no lugar do arquivo: erro claro ({e})")
e = erro_de(lambda: coleta_de(url=f"{B}/nao-existe.csv", modo="planilha"))
check(isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404, "arquivo inexistente: HTTP 404")
antes = config.ARQUIVO_MAX_BYTES
config.ARQUIVO_MAX_BYTES = 1000
e = erro_de(lambda: coleta_de(url=f"{B}/grande.csv", modo="planilha"))
config.ARQUIVO_MAX_BYTES = antes
check(isinstance(e, ValueError) and "ARQUIVO_MAX_BYTES" in str(e), f"arquivo acima do teto: recusado ({e})")

# pre-visualizacao
t = coleta.testar(coleta.ColetaConfig(url=f"{B}/mun/{{mun}}", variaveis="mun = municipios-pa-6"))
check(t["total_na_pagina"] == 1 and t["combinacoes"] == 144 and t["colunas"][:2] == ["mun", "mun_nome"] and not t["parcial"],
      f"Testar com variaveis: so o 1o pedido, e diz quantos serao ({t['combinacoes']})")
pedidos.clear()
t = coleta.testar(coleta.ColetaConfig(url=f"{B}/offset?start={{offset}}&count=3", passo=3, max_paginas=10))
check(t["total_na_pagina"] == 3 and len(pedidos) == 1 and t["avisos"] == [], "Testar com paginacao: uma pagina, sem aviso de limite")
antes_b, antes_l = coleta.PREVIA_MAX_BYTES, coleta.PREVIA_MAX_LINHAS
coleta.PREVIA_MAX_BYTES = 50_000
t = coleta.testar(coleta.ColetaConfig(url=f"{B}/grande.csv", modo="planilha"))
check(1000 < t["total_na_pagina"] < 40_000 and t["linhas"][0] == {"a": "0", "b": "x"} and t["parcial"],
      f"Testar com CSV maior que o teto da previa: le o comeco e diz que e parcial ({t['total_na_pagina']} linhas)")
e = erro_de(lambda: coleta.testar(coleta.ColetaConfig(url=f"{B}/planilha", modo="planilha")) if not
            setattr(coleta, "PREVIA_MAX_BYTES", 2000) else None)
check(isinstance(e, ValueError) and "pré-visualização" in str(e), f"Testar com planilha maior que o teto da previa: avisa ({e})")
coleta.PREVIA_MAX_BYTES = len(ZIP_GRANDE) // 2
t = coleta.testar(coleta.ColetaConfig(url=f"{B}/grande.zip", modo="planilha", filtro="uf = PA"))
check(1000 < t["total_na_pagina"] < 20_000 and t["parcial"] and t["colunas"] == ["uf", "n"]
      and any("'base_2026.csv'" in a for a in t["avisos"]),
      f"Testar com .zip maior que o teto da previa: mostra o comeco do CSV de dentro, com o filtro ({t['total_na_pagina']} "
      f"linhas; {t['avisos']})")
coleta.PREVIA_MAX_BYTES = antes_b
r = coleta_de(url=f"{B}/grande.zip", modo="planilha", filtro="uf = PA")
check(len(r) == 20_000, f"e a coleta de verdade le o arquivo inteiro ({len(r)} linhas do filtro)")
coleta.PREVIA_MAX_BYTES, coleta.PREVIA_MAX_LINHAS = antes_b, 500
t = coleta.testar(coleta.ColetaConfig(url=f"{B}/grande.csv", modo="planilha"))
check(t["total_na_pagina"] == 500 and t["parcial"], "Testar para de ler no teto de linhas e marca como parcial")
coleta.PREVIA_MAX_LINHAS = antes_l
t = coleta.testar(coleta.ColetaConfig(url=f"{B}/baixar?n={{n}}", modo="arquivo", variaveis="n = 1..3"))
check(t["total_na_pagina"] == 3 and t["linhas"][0]["tipo"] == "application/octet-stream"
      and [x["endereço"][-3:] for x in t["linhas"]] == ["n=1", "n=2", "n=3"], f"Testar no modo arquivo: lista os enderecos ({t['linhas'][0]})")
e = erro_de(lambda: coleta.testar(coleta.ColetaConfig(url=f"{B}/login", modo="arquivo")))
check(isinstance(e, ValueError) and "página (HTML)" in str(e), "Testar no modo arquivo: pagina no lugar do arquivo e erro")

# ---------- 6. catalogo de bases prontas ----------
cat = catalogo_bases.lista()
ids = [b["id"] for b in cat]
check(len(ids) == len(set(ids)) and len(cat) >= 20, f"catalogo: {len(cat)} bases, ids unicos")
auto = [b for b in cat if b["situacao"] in ("automatica", "pesada")]
check(all(b.get("config") and b.get("obs") and b.get("sigla") and len(b["sigla"]) <= 20 for b in auto),
      f"toda base automatica tem configuracao valida, observacao e sigla ({len(auto)})")
check(all(not b.get("config") and b.get("motivo") and b.get("como_obter") for b in cat if b["situacao"] == "manual"),
      "toda base sem via automatica diz o motivo e como obter")
check(all(b["config"]["url"].startswith("https://") for b in auto), "todas as receitas usam https")
check(routers.catalogo_de_bases() == cat, "rota /coletas/catalogo devolve o catalogo")
for b in auto:  # nenhuma receita pode quebrar a conferencia de destino do cadastro
    routers._destino_ok(coleta.ColetaConfig(**b["config"]))
check(True, "o primeiro endereco de cada receita passa pela conferencia de destino")

# ---------- 7. tarefas: do pedido ao arquivo gravado ----------
init_db()
enfileirados: list[dict] = []
tasks.download_document.apply_async = lambda args=None, **kw: enfileirados.append(args[0])
SUF = uuid.uuid4().hex[:6].upper()


def nova_fonte(sigla: str, **cfg) -> uuid.UUID:
    with SessionLocal() as s:
        sec = Secretaria(sigla=sigla, url_base=cfg["url"][:255], tipo="coleta", coleta_json=json.dumps(cfg))
        s.add(sec)
        s.commit()
        return sec.id


def roda(sec_id: uuid.UUID) -> ScrapingJob:
    with SessionLocal() as s:
        job = ScrapingJob(secretaria_id=sec_id, status=JobStatus.RUNNING, tipo="coleta")
        s.add(job)
        s.flush()
        s.add(JobPending(job_id=job.id, pending=1))
        s.commit()
        job_id = job.id
    tasks.coletar_fonte.run({"job_id": str(job_id), "secretaria_id": str(sec_id)})
    while enfileirados:  # o que a coleta pos na fila de download, em ordem
        tasks.download_document.run(enfileirados.pop(0))
    with SessionLocal() as s:
        job = s.get(ScrapingJob, job_id)
        s.expunge(job)
    return job


def docs_de(job_id) -> list[Documento]:
    with SessionLocal() as s:
        docs = s.scalars(select(Documento).where(Documento.job_id == job_id).order_by(Documento.url_origem)).all()
        for d in docs:
            s.expunge(d)
    return docs


def conteudo(path: str) -> bytes:
    with storage.abrir(storage.chave(path)) as f:
        return f.read()


# modo planilha -> CSV unico
sec = nova_fonte(f"PL{SUF}", url=f"{B}/dados.csv", modo="planilha", linha_cabecalho=3, filtro="UF = PA")
job = roda(sec)
d = docs_de(job.id)
check(job.status == JobStatus.COMPLETED and len(d) == 1 and d[0].status_download == DownloadStatus.SUCCESS,
      f"coleta de arquivo de dados concluida ({job.status}, {[x.erro for x in d]})")
linhas_csv = list(csv.reader(io.StringIO(conteudo(d[0].minio_path).decode("utf-8-sig"))))
check(linhas_csv == [["UF", "Município", "valor"], ["PA", "Belém", "1,5"], ["PA", "Santarém", "3"]],
      f"CSV gravado so com as linhas do filtro, acentos certos: {linhas_csv}")

# variaveis + aviso gravado no job
sec = nova_fonte(f"VA{SUF}", url=f"{B}/mun/{{mun}}", variaveis="mun = 150010, 150999, 150020")
job = roda(sec)
check(job.status == JobStatus.COMPLETED and "1 de 3 combinações" in (job.progresso_json or ""),
      f"coleta com variaveis: concluida, com o aviso do que ficou de fora ({job.progresso_json})")

# falhas com o motivo, sem ir para a fila de erros
sec = nova_fonte(f"PG{SUF}", url=f"{B}/login", modo="planilha")
job = roda(sec)
check(job.status == JobStatus.FAILED and "página (HTML)" in (docs_de(job.id)[0].erro or ""),
      f"pagina no lugar do arquivo: job falha com o motivo ({job.status})")
sec = nova_fonte(f"CF{SUF}", url=f"{B}/mun/1", variaveis="mun = 1")  # {mun} nao usado: configuracao que deixou de valer
job = roda(sec)
check(job.status == JobStatus.FAILED, f"configuracao invalida guardada no banco: job falha (nao derruba a tarefa): {job.status}")

# modo arquivo: guarda como veio, com nome e extensao certos
sec_arq = nova_fonte(f"AR{SUF}", url=f"{B}/baixar?n={{n}}", modo="arquivo", variaveis="n = 1, 2")
job = roda(sec_arq)
d = docs_de(job.id)
check(job.status == JobStatus.COMPLETED and len(d) == 2 and all(x.status_download == DownloadStatus.SUCCESS for x in d),
      f"modo arquivo: 2 enderecos, 2 arquivos ({job.status}, {[x.erro for x in d]})")
caminho1 = d[0].minio_path
check("/Mapa_do_Par" in caminho1 and caminho1.endswith(".zip") and f"/ar{SUF.lower()}/2024/" in caminho1,
      f"nome vem do Content-Disposition, ano da pasta vem do nome: {caminho1}")
check(conteudo(caminho1).startswith(b"PK\x03\x04conteudo-v1"), "o conteudo gravado e o que o site mandou")
check(d[1].minio_path == caminho1 and d[1].hash_sha256 is None, "segundo endereco com conteudo identico: aponta para o mesmo arquivo")

# roda de novo: o mesmo documento volta para a fila; o arquivo mudou -> baixa de novo, mesmo caminho
estado["versao"] = 2
job2 = roda(sec_arq)
d2 = docs_de(job2.id)
check(job2.status == JobStatus.COMPLETED and len(d2) == 2 and {x.id for x in d2} == {x.id for x in d},
      f"segunda coleta reaproveita os mesmos documentos ({job2.status}, {len(d2)})")
check(any(conteudo(x.minio_path).startswith(b"PK\x03\x04conteudo-v2") for x in d2),
      "o arquivo mudou no site: a segunda coleta guarda a versao nova")

for caminho, ext, tipo in (("/relatorio.php", ".pdf", "PDF servido por .php"), ("/texto", ".csv", "sem extensao: usa o tipo informado")):
    sec = nova_fonte(f"X{ext[1:3].upper()}{SUF}", url=f"{B}{caminho}", modo="arquivo")
    job = roda(sec)
    d = docs_de(job.id)
    check(job.status == JobStatus.COMPLETED and d[0].minio_path.endswith(ext) and ".php" not in d[0].minio_path,
          f"extensao pelo conteudo/tipo ({tipo}): {d[0].minio_path}")
for caminho, trecho in (("/login", "página (HTML)"), ("/nada", "vazio"), ("/sumiu.zip", "HTTP 404")):
    sec = nova_fonte(f"F{uuid.uuid4().hex[:5].upper()}", url=f"{B}{caminho}", modo="arquivo")
    job = roda(sec)
    d = docs_de(job.id)
    check(d[0].status_download == DownloadStatus.FAILED and trecho in (d[0].erro or ""),
          f"modo arquivo recusa {caminho}: {d[0].erro}")

# uma fonte comum (robo de PDFs) continua recusando o que nao e PDF/ZIP
with SessionLocal() as s:
    sec = Secretaria(sigla=f"CR{SUF}", url_base=B, tipo="crawl")
    s.add(sec)
    s.flush()
    job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING, tipo="crawl")
    s.add(job)
    s.flush()
    doc = Documento(secretaria_id=sec.id, job_id=job.id, url_origem=f"{B}/texto?crawl=1", status_download=DownloadStatus.PENDING)
    s.add(doc)
    s.add(JobPending(job_id=job.id, pending=1))
    s.commit()
    carga = {"url": doc.url_origem, "job_id": str(job.id), "secretaria_id": str(sec.id), "documento_id": str(doc.id)}
    doc_id = doc.id
tasks.download_document.run(carga)
with SessionLocal() as s:
    doc = s.get(Documento, doc_id)
    check(doc.status_download == DownloadStatus.FAILED and (doc.erro or "").startswith(tasks.ERRO_NAO_PDF),
          f"fonte de PDFs: um CSV continua sendo 'nao e PDF' ({doc.erro})")

# nomes de arquivo
for valor, nome in (('attachment; filename="a b.csv"', "a b.csv"), ("attachment; filename=dados.zip", "dados.zip"),
                    ("attachment; filename*=UTF-8''Relat%C3%B3rio%202024.pdf; filename=x.pdf", "Relatório 2024.pdf"),
                    ("inline", ""), ("", "")):
    check(tasks._nome_da_disposicao(valor) == nome, f"Content-Disposition {valor!r} -> {nome!r}")

srv.shutdown()
raise SystemExit(1 if falhas else 0)
