"""Arquivos do Drive citados no JavaScript de sites SPA (sem rede)."""
from app import spa_js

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
assert set(achados) == {ID1, ID2}, achados
assert achados[ID1].startswith("Edital nº 01/2025"), achados
assert spa_js.links_drive_em_js(JS_CONTRATOS) == {ID3: ""}

url = spa_js.url_download(ID1, "Edital nº 01/2025 – Abertura")
assert f"id={ID1}" in url and url.endswith(".pdf") and "nome=" in url, url
assert "2025" in url

dados = {"https://x.pa.gov.br/assets/index-1.js": JS_INDEX, "https://x.pa.gov.br/assets/contratos-AbC123.js": JS_CONTRATOS}
spa_js._baixa_js = lambda u: dados[u]
docs = spa_js.documentos_do_drive("https://x.pa.gov.br/editais", HTML)
assert len(docs) == 3, docs  # segue o chunk citado no index
assert any(ID3 in d for d in docs)
assert spa_js.documentos_do_drive("https://x.pa.gov.br/", "<a href='https://drive.google.com/file/d/" + ID1 + "/view'>") == []
assert spa_js.documentos_do_drive("https://x.pa.gov.br/", "<html>sem script</html>") == []
print("ok")

# planilhas do Google Sheets e arquivos .zip / .xlsx
SHEET = "1NgRZ7xNijFELivgoGSuVddakALz4lyRH"
spa_js._baixa_js = lambda u: "x=`https://docs.google.com/spreadsheets/d/" + SHEET + "/edit?usp=drive_link`"
docs = spa_js.documentos_do_drive("https://x.pa.gov.br/transparencia", HTML)
assert len(docs) == 1 and f"/d/{SHEET}/export?format=xlsx" in docs[0] and docs[0].endswith(".xlsx"), docs

import io
from app import tasks

d, _ = tasks.extract_links("https://s.pa.gov.br/lic", '<a href="/m/Edital_PE_12.zip">e</a><a href="/m/a.pdf">p</a><a href="/x.docx">d</a>', "")
assert sorted(u.rsplit("/", 1)[1] for u in d) == ["Edital_PE_12.zip", "a.pdf", "x.docx"], d
assert tasks._filename_from_url("https://s.pa.gov.br/m/Edital_PE_12.zip") == "Edital_PE_12.zip"
assert tasks._filename_from_url(docs[0]).endswith(".xlsx")
assert tasks._minio_path("GDP", "https://s.pa.gov.br/m/2026/Edital_PE_12.zip").endswith(".zip")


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


import hashlib
for corpo, ok in ((b"%PDF-1.4 x", True), (b"PK\x03\x04zip", True), (b"<html>pagina</html>", False)):
    tmp = io.BytesIO()
    size, first, trunc = tasks._stream_to_tmp(_Cli(corpo), "u", tmp, hashlib.sha256())
    assert (not trunc) == ok, (corpo, trunc)
print("ok2")

# links do Drive / Sheets em paginas HTML comuns
html = (f'<a href="https://drive.google.com/file/d/{ID1}/view?usp=sharing">Regulamento 2024</a>'
        f'<a href="https://docs.google.com/spreadsheets/d/{SHEET}/edit">https://docs.google.com/spreadsheets/d/{SHEET}/edit</a>'
        '<a href="https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrSt">pasta</a><a href="/sobre">sobre</a>')
d, p = tasks.extract_links("https://s.pa.gov.br/portarias", html, "")
assert len(d) == 2, d
assert any(f"id={ID1}" in u and "nome=Regulamento_2024" in u for u in d), d
assert any(f"/d/{SHEET}/export" in u for u in d), d
assert p == ["https://s.pa.gov.br/sobre"], p
print("ok3")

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
assert len(arqs) == 2, arqs
assert any(f"/d/{SHEET}/export" in u for u in arqs) and any(f"id={ID1}" in u and "nome=Ata_01" in u for u in arqs), arqs
d, p = tasks.extract_links("https://s.pa.gov.br/x", '<a href="https://drive.google.com/drive/folders/' + PASTA + '">pasta</a>', "")
assert len(d) == 2, d
assert spa_js.links_google("https://drive.google.com/drive/folders/" + "x" * 5, "") == []  # id curto demais: ignora
d, _ = tasks.extract_links("https://s.pa.gov.br/x", '<a href="/m/modelo.docx">m</a>', "")
assert [u.rsplit("/", 1)[1] for u in d] == ["modelo.docx"], d
assert tasks._minio_path("GDP", "https://s.pa.gov.br/m/2026/modelo.docx").endswith(".docx")
print("ok4")
