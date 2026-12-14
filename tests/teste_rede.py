"""Protecao de rede: a coleta nao alcanca os servicos internos (nome, IP,
redirecionamento, DNS que muda), cabecalhos da fonte nao vazam num
redirecionamento, teto de bytes e o filtro do Chrome headless."""
import http.server
import ipaddress
import json
import re
import socket
import threading

import httpcore
import httpx

from app import coleta, config, http_client, rede

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


def erro_de(fn):
    try:
        fn()
    except Exception as e:  # o teste quer o tipo do erro
        return e
    return None


config.DESTINOS_PERMITIDOS = ""
REDES = (ipaddress.ip_network("172.18.0.0/16"), ipaddress.ip_network("192.168.16.0/20"),
         ipaddress.ip_network("192.168.65.254/32"))
rede.redes_internas = lambda: REDES  # redes "do container" conhecidas no teste

# ---------- 1. tabela de rotas do container ----------
ROTAS = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0
eth0\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0
eth1\t0010A8C0\t00000000\t0001\t0\t0\t0\t00F0FFFF\t0\t0\t0
eth0\t0000000A\t010012AC\t0003\t0\t0\t0\t000000FF\t0\t0\t0
""".splitlines()
got = [str(r) for r in rede._rotas_diretas(ROTAS)]
check(got == ["172.18.0.0/16", "192.168.16.0/20"],
      f"rotas: redes ligadas ao container (sem a rota padrao nem rota por gateway): {got}")

# ---------- 2. IPs ----------
for ip in ("127.0.0.1", "127.9.9.9", "0.0.0.0", "0.1.2.3", "169.254.169.254", "224.0.0.1", "240.0.0.1",
           "255.255.255.255", "100.100.100.200", "172.18.0.5", "192.168.20.1", "192.168.65.254",
           "::1", "::", "fe80::1", "fd00:ec2::254", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
           "2002:7f00:1::1", "ff02::1"):
    check(rede.ip_bloqueado(ipaddress.ip_address(ip)), f"bloqueia o IP {ip}")
for ip in ("8.8.8.8", "200.242.1.1", "10.1.2.3", "192.168.1.10", "172.16.5.5", "2606:4700::1111"):
    check(not rede.ip_bloqueado(ipaddress.ip_address(ip)), f"libera o IP {ip} (internet ou intranet de orgao)")

# ---------- 3. nomes e URLs (sem DNS de verdade: nomes .invalid nao resolvem) ----------
for url in ("http://localhost:8000/", "http://LOCALHOST./", "http://minio:9000/x", "http://rabbitmq:15672/api",
            "http://app.localhost/", "http://host.docker.internal:5432/", "http://metadata.google.internal/",
            "http://127.0.0.1/", "http://[::1]:8000/", "http://169.254.169.254/latest/meta-data",
            "http://2130706433/", "http://172.18.0.3:5555/", "http://[::ffff:7f00:1]/", "http:///sem-host"):
    e = erro_de(lambda u=url: rede.checa_url(u))
    check(isinstance(e, rede.DestinoBloqueado) and isinstance(e, ValueError), f"checa_url bloqueia {url}")
for url in ("https://dados.pa.gov.br.invalid/api", "http://10.1.2.3/intranet", "https://192.168.1.10/"):
    check(erro_de(lambda u=url: rede.checa_url(u)) is None, f"checa_url libera {url}")

# DNS que aponta um nome publico para um IP interno
getaddrinfo_original = socket.getaddrinfo


def dns_falso(mapa):
    def resolve(host, porta, *a, **k):
        if host in mapa:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (mapa[host], porta or 0))]
        return getaddrinfo_original(host, porta, *a, **k)
    return resolve


socket.getaddrinfo = dns_falso({"interno.exemplo.invalid": "127.0.0.1", "publico.exemplo.invalid": "200.242.1.1"})
try:
    e = erro_de(lambda: rede.checa_url("https://interno.exemplo.invalid/x"))
    check(isinstance(e, rede.DestinoBloqueado), "checa_url: nome publico que resolve para 127.0.0.1 e bloqueado")
    check(erro_de(lambda: rede.checa_url("https://publico.exemplo.invalid/x")) is None, "checa_url: nome com IP publico passa")
    # o transporte conecta no IP conferido (nao resolve de novo na conexao)
    conectou = []
    original = httpcore.SyncBackend.connect_tcp

    def registra(self, host, port, timeout=None, local_address=None, socket_options=None):
        conectou.append(host)
        raise httpcore.ConnectError("sem rede no teste")

    httpcore.SyncBackend.connect_tcp = registra
    try:
        with http_client.new_client() as c:
            e = erro_de(lambda: c.get("http://publico.exemplo.invalid/x"))
        check(isinstance(e, httpx.ConnectError) and conectou == ["200.242.1.1"],
              f"transporte: abre a conexao no IP conferido, nao no nome ({conectou})")
        conectou.clear()
        with http_client.new_client() as c:
            e = erro_de(lambda: c.get("http://interno.exemplo.invalid/x"))
        check(isinstance(e, rede.DestinoBloqueado) and conectou == [],
              f"transporte: nome que resolve para IP interno nem conecta: {e!r}")
    finally:
        httpcore.SyncBackend.connect_tcp = original
finally:
    socket.getaddrinfo = getaddrinfo_original

check(isinstance(rede.TransporteSeguro()._pool._network_backend, rede._RedeSegura),
      "TransporteSeguro instala a conexao conferida no pool do httpx (versao do httpx/httpcore compativel)")

# ---------- 4. servidor real em 127.0.0.1: bloqueado, e liberado por DESTINOS_PERMITIDOS ----------
class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/redireciona"):
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/ok")
            self.end_headers()
            return
        corpo = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}"

with http_client.new_client() as c:
    e = erro_de(lambda: c.get(f"{base}/ok"))
check(isinstance(e, rede.DestinoBloqueado), f"pedido real para 127.0.0.1 e bloqueado: {e!r}")
config.DESTINOS_PERMITIDOS = "127.0.0.1"
with http_client.new_client() as c:
    r = c.get(f"{base}/ok")
check(r.status_code == 200 and r.text == "ok", "DESTINOS_PERMITIDOS=127.0.0.1 libera o destino")
with http_client.new_client() as c:
    e = erro_de(lambda: c.get(f"{base}/redireciona"))
check(isinstance(e, rede.DestinoBloqueado), f"redirecionamento para localhost (nao liberado) e bloqueado: {e!r}")
config.DESTINOS_PERMITIDOS = ""
srv.shutdown()

# com proxy: confere nome e DNS a cada pedido (o IP final e do proxy)
proxy_original = config.PROXY_POOL
config.PROXY_POOL = ["http://proxy.exemplo.invalid:3128"]
try:
    with http_client.new_client() as c:
        e = erro_de(lambda: c.get("http://rabbitmq:15672/api/overview"))
    check(isinstance(e, rede.DestinoBloqueado), f"com proxy, destino interno tambem e bloqueado: {e!r}")
finally:
    config.PROXY_POOL = proxy_original

# ---------- 5. coleta: chave de API nao segue redirecionamento para outro host ----------
vistos = []


def fonte(req):
    vistos.append((req.url.host, req.headers.get("x-api-key")))
    if req.url.host == "api.fonte.invalid":
        return httpx.Response(302, headers={"Location": "https://outro.invalid/dados"})
    return httpx.Response(200, json={"data": [{"a": 1}]})


new_client_original = http_client.new_client
http_client.new_client = lambda **kw: httpx.Client(
    transport=httpx.MockTransport(fonte), follow_redirects=True, event_hooks=kw.get("event_hooks"))
try:
    cfg = coleta.ColetaConfig(url="https://api.fonte.invalid/lista", cabecalhos="X-Api-Key: s3cr3t")
    linhas = coleta._pagina(cfg, cfg.url)
finally:
    http_client.new_client = new_client_original
check(vistos == [("api.fonte.invalid", "s3cr3t"), ("outro.invalid", None)] and linhas == [{"a": 1}],
      f"coleta: X-Api-Key vai so para o host da fonte, nao para o redirecionamento: {vistos}")

# ---------- 6. teto de bytes ----------
def cliente(corpo: bytes, tamanho_dito: bool):
    def h(req):
        if tamanho_dito:
            return httpx.Response(200, content=corpo)
        return httpx.Response(200, content=iter([corpo[:10], corpo[10:]]))  # sem Content-Length
    return httpx.Client(transport=httpx.MockTransport(h))


for dito in (True, False):
    e = erro_de(lambda d=dito: http_client.get(cliente(b"x" * 500, d), "https://a.invalid/", limite=100))
    check(isinstance(e, http_client.RespostaGrande), f"resposta acima do teto (Content-Length {'dito' if dito else 'ausente'}) -> RespostaGrande")
r, corpo = http_client.get(cliente(b"x" * 50, False), "https://a.invalid/", limite=100)
check(corpo == b"x" * 50, "resposta abaixo do teto e lida inteira")

# ---------- 7. Chrome headless (Browserless) ----------
padroes = [re.compile(p) for p in rede.padroes_chrome()]


def recusado(url):
    return any(p.search(url) for p in padroes)


for url in ("http://localhost:3000/", "http://rabbitmq:15672/#/", "http://flower:5555/", "http://api:8000/api/v1",
            "http://user:senha@postgres:5432/", "http://127.0.0.1:8000/", "http://[::1]/", "http://0.0.0.0/",
            "http://169.254.169.254/latest/", "http://host.docker.internal:15672/", "http://x.localhost/",
            "http://172.18.0.4/", "http://192.168.65.254:5432/", "http://192.168.20.7/", "ws://localhost:3000/",
            "https://metadata.google.internal./computeMetadata"):
    check(recusado(url), f"Chrome: recusa {url}")
for url in ("https://www.sefa.pa.gov.br/portal", "https://cdn.jsdelivr.net/npm/x.js", "http://10.1.2.3/intranet",
            "http://192.168.1.10/", "https://172.180.1.1/", "https://fonts.googleapis.com/css?x=localhost",
            "https://exemplo.com/?redirect=http://127.0.0.1/", "data:text/html,oi"):
    check(not recusado(url), f"Chrome: libera {url}")

pedidos = []


def browserless(aceita_filtro):
    def h(req):
        corpo = json.loads(req.content)
        pedidos.append(corpo)
        if "rejectRequestPattern" in corpo and not aceita_filtro:
            return httpx.Response(400, text='"rejectRequestPattern" is not allowed')
        return httpx.Response(200, text="<html>renderizada</html>")
    return h


for aceita in (True, False):
    pedidos.clear()
    http_client.new_client = lambda aceita=aceita, **kw: httpx.Client(transport=httpx.MockTransport(browserless(aceita)))
    try:
        html = http_client.render("https://portal.exemplo.invalid/")
    finally:
        http_client.new_client = new_client_original
    if aceita:
        check(html == "<html>renderizada</html>" and len(pedidos) == 1
              and pedidos[0]["rejectRequestPattern"] == rede.padroes_chrome(),
              "render: manda os padroes de enderecos internos ao Browserless")
    else:
        check(html == "<html>renderizada</html>" and len(pedidos) == 2 and "rejectRequestPattern" not in pedidos[1],
              "render: Browserless antigo (recusa a opcao) -> renderiza sem o filtro")

pedidos.clear()
http_client.new_client = lambda **kw: httpx.Client(transport=httpx.MockTransport(browserless(True)))
try:
    e = erro_de(lambda: http_client.render("http://rabbitmq:15672/"))
finally:
    http_client.new_client = new_client_original
check(isinstance(e, rede.DestinoBloqueado) and pedidos == [], "render: destino interno nem chega ao Browserless")

# erro do Browserless nao leva o token do servico para o log/motivo da falha
token_original, config.BROWSERLESS_TOKEN = config.BROWSERLESS_TOKEN, "s3gr3d0-do-chrome"


def falha_500(req):
    return httpx.Response(500, text="erro interno")


def sem_conexao(req):
    raise httpx.ConnectError(f"falhou ao conectar em {req.url}", request=req)


try:
    for handler, tipo in ((falha_500, httpx.HTTPStatusError), (sem_conexao, httpx.ConnectError)):
        http_client.new_client = lambda h=handler, **kw: httpx.Client(transport=httpx.MockTransport(h))
        e = erro_de(lambda: http_client.render("https://portal.exemplo.invalid/"))
        tudo = f"{e} {e!r} {e.request.url} {e.__cause__} {e.__context__ if not e.__suppress_context__ else ''}"
        check(isinstance(e, tipo) and "s3gr3d0" not in tudo and "token=***" in str(e.request.url),
              f"render: {tipo.__name__} sem o token do Chrome na mensagem nem na URL: {e}")
    check(http_client.sem_token("x http://b:3000/content?token=abc&y=1 s3gr3d0-do-chrome")
          == "x http://b:3000/content?token=***&y=1 ***", "sem_token: tira o parametro e o valor solto")
finally:
    http_client.new_client = new_client_original
    config.BROWSERLESS_TOKEN = token_original

# ---------- 8. download de documento: destino bloqueado / arquivo grande = falha com motivo ----------
import io  # noqa: E402
import uuid  # noqa: E402

from app import tasks  # noqa: E402
from app.database import SessionLocal, init_db  # noqa: E402
from app.models import Documento, DownloadStatus, JobPending, JobStatus, ScrapingJob, Secretaria  # noqa: E402

init_db()
with SessionLocal() as s:
    sec = Secretaria(sigla=f"R{uuid.uuid4().hex[:6]}".upper(), url_base="https://portal.exemplo.invalid/")
    s.add(sec)
    s.flush()
    job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING)
    s.add(job)
    s.flush()
    s.add(JobPending(job_id=job.id, pending=1))
    doc = Documento(secretaria_id=sec.id, job_id=job.id, url_origem="http://127.0.0.1:9/edital.pdf",
                    status_download=DownloadStatus.PENDING)
    s.add(doc)
    s.commit()
    jid, did = job.id, doc.id
e = erro_de(lambda: tasks.download_document.run(
    {"url": "http://127.0.0.1:9/edital.pdf", "job_id": str(jid), "documento_id": str(did)}))
with SessionLocal() as s:
    d, p = s.get(Documento, did), s.get(JobPending, jid).pending
check(e is None and d.status_download == DownloadStatus.FAILED and "bloqueado" in (d.erro or "") and p == 0,
      f"download para destino interno: documento FAILED com o motivo, sem nova tentativa ({e!r}, {d.erro!r})")


class _Grande:
    headers = {}

    def raise_for_status(self):
        pass

    def iter_bytes(self, n):
        while True:
            yield b"%PDF-" + b"x" * 1000

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class _CliGrande:
    def stream(self, m, u):
        return _Grande()


limite_original, config.ARQUIVO_MAX_BYTES = config.ARQUIVO_MAX_BYTES, 50_000
try:
    e = erro_de(lambda: tasks._stream_to_tmp(_CliGrande(), "https://x.invalid/a.pdf", io.BytesIO(), tasks.hashlib.sha256()))
finally:
    config.ARQUIVO_MAX_BYTES = limite_original
check(isinstance(e, tasks.ArquivoGrande) and "ARQUIVO_MAX_BYTES" in str(e),
      f"documento que nunca termina para no teto (ARQUIVO_MAX_BYTES): {e!r}")

raise SystemExit(1 if falhas else 0)
