"""Download: se o http:// nao conecta, tenta https:// do mesmo endereco."""
import hashlib
import io

import httpx

from app import tasks

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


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
    def __init__(self, http_ok):
        self.http_ok = http_ok
        self.visitadas = []

    def stream(self, m, u):
        self.visitadas.append(u)
        if u.startswith("http://") and not self.http_ok:
            raise httpx.ConnectTimeout("sem resposta em http")
        return _Resp(b"%PDF-1.4 conteudo")


tmp = io.BytesIO()
c = _Cli(http_ok=False)
size, first, trunc, sha = tasks._stream_https_se_preciso(c, "http://www.saude.pa.gov.br/a.pdf", tmp)
check(c.visitadas == ["http://www.saude.pa.gov.br/a.pdf", "https://www.saude.pa.gov.br/a.pdf"], f"tenta http e cai para https: {c.visitadas}")
check(first == b"%PDF-" and not trunc and size == len(b"%PDF-1.4 conteudo"), "baixou o PDF pelo https")
check(sha.hexdigest() == hashlib.sha256(b"%PDF-1.4 conteudo").hexdigest(), "hash so do download que valeu")

tmp = io.BytesIO()
c = _Cli(http_ok=True)
tasks._stream_https_se_preciso(c, "http://ok.pa.gov.br/a.pdf", tmp)
check(c.visitadas == ["http://ok.pa.gov.br/a.pdf"], "se o http funciona, nao troca")

c = _Cli(http_ok=False)
c.stream = lambda m, u: (_ for _ in ()).throw(httpx.ConnectTimeout("fora"))
try:
    tasks._stream_https_se_preciso(c, "https://x.pa.gov.br/a.pdf", io.BytesIO())
    check(False, "https que nao conecta deve levantar erro")
except httpx.ConnectTimeout:
    check(True, "https que nao conecta levanta o erro (retry normal)")
# arquivo .rar publicado com nome .zip (ex.: gasdopara.com.br) tambem e aceito
class _CliRar(_Cli):
    def stream(self, m, u):
        return _Resp(b"Rar!\x1a\x07\x01\x00conteudo")


tmp = io.BytesIO()
size, first, trunc, sha = tasks._stream_https_se_preciso(_CliRar(http_ok=True), "https://x.pa.gov.br/e.zip", tmp)
check(not trunc and size > 0, "rar com nome .zip e aceito")
class _CliHtml(_Cli):
    def stream(self, m, u):
        return _Resp(b"<html>pagina de erro</html>")


tmp = io.BytesIO()
_s, _f, trunc, _h = tasks._stream_https_se_preciso(_CliHtml(http_ok=True), "https://x.pa.gov.br/e.zip", tmp)
check(trunc, "pagina HTML continua recusada")

raise SystemExit(1 if falhas else 0)
