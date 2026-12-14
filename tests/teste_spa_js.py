"""Arquivos do Drive citados no JavaScript de sites SPA (sem rede: toda pasta do
Drive e todo .js vem de funcoes falsas ou de um transporte falso)."""
import hashlib
import io

import httpx

from app import http_client, spa_js, tasks

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


# nenhuma pasta do Drive sai para a rede neste teste (antes o caso 'ok3'
# consultava drive.google.com de verdade)
_html_pasta_original = spa_js._html_pasta
spa_js._html_pasta = lambda i: ""

ID1 = "1NJ-IPCxovdn8hmiWeHNRkt8-02rjFP_m"
ID2 = "1w5e4g5x0BN95ykYq4YiQ3jQllu9YLi8j"
ID3 = "1GHsR6GsWXf2HX0BYHGlHBVkV2ns9SEit"

JS_INDEX = (
    "x=[{docs:[{label:`Edital nº 01/2025 – Abertura`,href:`https://drive.google.com/file/d/" + ID1 + "/view?usp=x`},"
    "{label:`Notice 01`,href:`https://drive.google.com/file/d/" + ID2 + "/view`}]}];"
    "import(`./contratos-AbC123.js`)"
)
JS_CONTRATOS = "y=`https://drive.google.com/file/d/" + ID3 + "/view`"
HTML = '<html><body><div id="root"></div><script src="/assets/index-1.js"></script></body></html>'

achados = spa_js.links_drive_em_js(JS_INDEX)
check(set(achados) == {ID1, ID2} and achados[ID1].startswith("Edital nº 01/2025"), "ids e rotulos do Drive no .js")
check(spa_js.links_drive_em_js(JS_CONTRATOS) == {ID3: ""}, "id sem rotulo")

url = spa_js.url_download(ID1, "Edital nº 01/2025 – Abertura")
check(f"id={ID1}" in url and url.endswith(".pdf") and "nome=" in url and "2025" in url, "nome sem extensao ganha .pdf")
check(spa_js.url_download(ID1, "Planilha 2025.xlsx").endswith("nome=Planilha_2025.xlsx"),
      "nome com extensao conhecida NAO ganha .pdf (antes: 'Planilha_2025.xlsx.pdf')")
check(spa_js.url_download(ID1, "Edital.PDF").endswith("nome=Edital.PDF"), "extensao em maiusculas tambem conta")
check(spa_js.url_download(ID1, "Ata 01.2025").endswith("nome=Ata_01.2025.pdf"), "'.2025' nao e extensao: ganha .pdf")
check(spa_js.url_download(ID1).endswith("confirm=t"), "sem nome: sem 'nome=' na URL")

dados = {"https://x.pa.gov.br/assets/index-1.js": JS_INDEX, "https://x.pa.gov.br/assets/contratos-AbC123.js": JS_CONTRATOS}
_baixa_js_original = spa_js._baixa_js
spa_js._baixa_js = lambda u: dados[u]
docs = spa_js.documentos_do_drive("https://x.pa.gov.br/editais", HTML)
check(len(docs) == 3 and any(ID3 in d for d in docs), "segue o chunk citado no index")
check(spa_js.documentos_do_drive("https://x.pa.gov.br/", "<a href='https://drive.google.com/file/d/" + ID1 + "/view'>") == [],
      "Drive ja no HTML: o extrator normal pega")
check(spa_js.documentos_do_drive("https://x.pa.gov.br/", "<html>sem script</html>") == [], "pagina sem script")

# planilhas do Google Sheets e arquivos .zip / .xlsx
SHEET = "1NgRZ7xNijFELivgoGSuVddakALz4lyRH"
spa_js._baixa_js = lambda u: "x=`https://docs.google.com/spreadsheets/d/" + SHEET + "/edit?usp=drive_link`"
docs = spa_js.documentos_do_drive("https://x.pa.gov.br/transparencia", HTML)
check(len(docs) == 1 and f"/d/{SHEET}/export?format=xlsx" in docs[0] and docs[0].endswith(".xlsx"), "planilha vira .xlsx")

d, _ = tasks.extract_links("https://s.pa.gov.br/lic", '<a href="/m/Edital_PE_12.zip">e</a><a href="/m/a.pdf">p</a><a href="/x.docx">d</a>', "")
check(sorted(u.rsplit("/", 1)[1] for u in d) == ["Edital_PE_12.zip", "a.pdf", "x.docx"], "links .zip/.pdf/.docx")
check(tasks._filename_from_url("https://s.pa.gov.br/m/Edital_PE_12.zip") == "Edital_PE_12.zip", "nome .zip")
check(tasks._filename_from_url(docs[0]).endswith(".xlsx"), "nome da planilha .xlsx")
check(tasks._minio_path("GDP", "https://s.pa.gov.br/m/2026/Edital_PE_12.zip").endswith(".zip"), "caminho .zip")


class _Resp:
    def __init__(self, corpo):
        self.corpo = corpo

    def raise_for_status(self):
        pass

    def iter_bytes(self, n):
        yield self.corpo

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class _Cli:
    def __init__(self, corpo):
        self.corpo = corpo

    def stream(self, m, u):
        return _Resp(self.corpo)


for corpo, ok in ((b"%PDF-1.4 x", True), (b"PK\x03\x04zip", True), (b"<html>pagina</html>", False)):
    tmp = io.BytesIO()
    size, first, trunc = tasks._stream_to_tmp(_Cli(corpo), "u", tmp, hashlib.sha256())
    check((not trunc) == ok, f"_stream_to_tmp aceita/recusa {corpo[:8]!r}")

# links do Drive / Sheets em paginas HTML comuns (a pasta citada nao sai para a rede)
html = (f'<a href="https://drive.google.com/file/d/{ID1}/view?usp=sharing">Regulamento 2024</a>'
        f'<a href="https://docs.google.com/spreadsheets/d/{SHEET}/edit">https://docs.google.com/spreadsheets/d/{SHEET}/edit</a>'
        '<a href="https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrSt">pasta</a><a href="/sobre">sobre</a>')
d, p = tasks.extract_links("https://s.pa.gov.br/portarias", html, "")
check(len(d) == 2 and any(f"id={ID1}" in u and "nome=Regulamento_2024" in u for u in d)
      and any(f"/d/{SHEET}/export" in u for u in d), "Drive e Sheets em HTML comum")
check(p == ["https://s.pa.gov.br/sobre"], "link comum segue como pagina")

# pastas do Drive e .docx
PASTA = "1eVyYvqejz6N8BAOxrX97YyIZfauTF-6g"
SUB = "1AbCdEfGhIjKlMnOpQrStUv"
html_pasta = {
    PASTA: ('<a href="https://docs.google.com/spreadsheets/d/' + SHEET + '/edit?usp=drive_web"><div>'
            '<div class="flip-entry-title">CONTRATOS 2026</div></div></a>'
            '<a href="https://drive.google.com/drive/folders/' + SUB + '"><div class="flip-entry-title">Subpasta</div></a>'),
    SUB: '<a href="https://drive.google.com/file/d/' + ID1 + '/view"><div class="flip-entry-title">Ata 01</div></a>',
}
spa_js._html_pasta = lambda i: html_pasta[i]
arqs = spa_js.arquivos_da_pasta(PASTA)
check(len(arqs) == 2 and any(f"/d/{SHEET}/export" in u for u in arqs)
      and any(f"id={ID1}" in u and "nome=Ata_01" in u for u in arqs), "pasta com subpasta")
d, p = tasks.extract_links("https://s.pa.gov.br/x", '<a href="https://drive.google.com/drive/folders/' + PASTA + '">pasta</a>', "")
check(len(d) == 2, "pasta do Drive num <a> vira os arquivos dela")
check(spa_js.links_google("https://drive.google.com/drive/folders/" + "x" * 5, "") == [], "id de pasta curto demais: ignora")
d, _ = tasks.extract_links("https://s.pa.gov.br/x", '<a href="/m/modelo.docx">m</a>', "")
check([u.rsplit("/", 1)[1] for u in d] == ["modelo.docx"], "link .docx")
check(tasks._minio_path("GDP", "https://s.pa.gov.br/m/2026/modelo.docx").endswith(".docx"), "caminho .docx")

# ---- cache com validade (antes: lru_cache sem validade, pasta nova nunca aparecia)
spa_js._html_pasta = _html_pasta_original
spa_js._baixa_js = _baixa_js_original
pedidos = []
corpo_pasta = {"v": "versao 1"}
JS_GRANDE = b"a" * 50


def handler(req):
    pedidos.append(str(req.url))
    if "embeddedfolderview" in str(req.url):
        if "falha" in str(req.url):
            return httpx.Response(503)
        return httpx.Response(200, text=corpo_pasta["v"])
    return httpx.Response(200, content=JS_GRANDE, headers={"content-type": "application/javascript"})


new_client_original = http_client.new_client
http_client.new_client = lambda **kw: httpx.Client(transport=httpx.MockTransport(handler))
relogio = {"t": 1000.0}
agora_original = spa_js._agora
spa_js._agora = lambda: relogio["t"]
try:
    spa_js._html_pasta.cache_clear()
    spa_js._baixa_js.cache_clear()
    a = spa_js._html_pasta("PASTA1")
    corpo_pasta["v"] = "versao 2"
    b = spa_js._html_pasta("PASTA1")
    check(a == b == "versao 1" and len(pedidos) == 1, "pasta do Drive em cache dentro da validade")
    relogio["t"] += spa_js.CACHE_TTL + 1
    c = spa_js._html_pasta("PASTA1")
    check(c == "versao 2" and len(pedidos) == 2, "passada a validade (~10 min), a pasta e lida de novo")
    try:
        spa_js._html_pasta("falha")
    except httpx.HTTPStatusError:
        pass
    n = len(pedidos)
    try:
        spa_js._html_pasta("falha")
    except httpx.HTTPStatusError:
        pass
    check(len(pedidos) == n + 1, "falha nao entra no cache")
    check(spa_js.arquivos_da_pasta("falha") == [], "pasta que nao abre: [] (aviso no log)")

    limite_original = spa_js.MAX_BYTES_JS
    spa_js.MAX_BYTES_JS = 10
    try:
        js = spa_js._baixa_js("https://x.pa.gov.br/a.js")
    finally:
        spa_js.MAX_BYTES_JS = limite_original
    check(js == "a" * 10, f".js lido em streaming e cortado em MAX_BYTES_JS bytes ({len(js)})")
    n = len(pedidos)
    spa_js._baixa_js("https://x.pa.gov.br/a.js")
    check(len(pedidos) == n, ".js em cache dentro da validade")
finally:
    http_client.new_client = new_client_original
    spa_js._agora = agora_original
    spa_js._html_pasta.cache_clear()
    spa_js._baixa_js.cache_clear()

print("\nFALHAS:", falhas)
raise SystemExit(1 if falhas else 0)
