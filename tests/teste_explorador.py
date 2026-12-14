"""Explorador de arquivos do servidor (ferramentas/explorar_arquivos.py): nao
serve ocultos nem por caminho direto, so atende pelo proprio computador (Host)
e pagina raspada (HTML/SVG) so sai como download."""
import http.client
import importlib.util
import pathlib
import sys
import tempfile
import threading

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


raiz = pathlib.Path(tempfile.mkdtemp())
(raiz / "SESPA" / "2024").mkdir(parents=True)
(raiz / "SESPA" / "2024" / "edital.pdf").write_bytes(b"%PDF-1.4 edital")
(raiz / "SESPA" / "pagina.html").write_text("<script>alert(1)</script>", encoding="utf-8")
(raiz / "SESPA" / "figura.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>",
                                           encoding="utf-8")
(raiz / ".drive").mkdir()
(raiz / ".drive" / "rclone.conf").write_text("token = segredo", encoding="utf-8")
(raiz / "SESPA" / ".parcial-abc").write_bytes(b"pela metade")

argv_original = sys.argv
sys.argv = ["explorar_arquivos.py", str(raiz), "0"]
try:
    caminho = pathlib.Path(__file__).resolve().parent.parent / "ferramentas" / "explorar_arquivos.py"
    spec = importlib.util.spec_from_file_location("explorar_arquivos", caminho)
    exp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(exp)
finally:
    sys.argv = argv_original

servidor = exp.ThreadingHTTPServer(("127.0.0.1", 0), exp.Explorador)
porta = servidor.server_address[1]
threading.Thread(target=servidor.serve_forever, daemon=True).start()


def pede(caminho: str, host: str | None = None):
    c = http.client.HTTPConnection("127.0.0.1", porta, timeout=10)
    c.putrequest("GET", caminho, skip_host=True)
    c.putheader("Host", host if host is not None else f"localhost:{porta}")
    c.endheaders()
    r = c.getresponse()
    corpo = r.read()
    c.close()
    return r.status, dict((k.lower(), v) for k, v in r.getheaders()), corpo


s, h, corpo = pede("/")
check(s == 200 and b"SESPA" in corpo and b".drive" not in corpo and "default-src 'none'" in h.get(
    "content-security-policy", ""), "listagem: sem ocultos e sem script permitido")
s, h, corpo = pede("/SESPA/2024/edital.pdf")
check(s == 200 and corpo.startswith(b"%PDF") and h["content-disposition"].startswith("inline")
      and h.get("x-content-type-options") == "nosniff", "PDF abre no navegador (nosniff)")
for oculto in ("/.drive/rclone.conf", "/%2Edrive/rclone.conf", "/SESPA/../.drive/rclone.conf",
               "/SESPA/.parcial-abc", "/.drive/"):
    s, _, corpo = pede(oculto)
    check(s == 404 and b"segredo" not in corpo, f"oculto por caminho direto: {oculto} -> {s}")
s, h, _ = pede("/SESPA/pagina.html")
check(s == 200 and h["content-disposition"].startswith("attachment"), "HTML raspado: so como download")
s, h, _ = pede("/SESPA/figura.svg")
check(s == 200 and h["content-disposition"].startswith("attachment"), "SVG (pode ter script): so como download")
for host in ("127.0.0.1:8001", "localhost", "[::1]:8001"):
    s, _, _ = pede("/", host=host)
    check(s == 200, f"Host {host}: atende")
for host in ("site-malicioso.exemplo:8001", "localhost.site-malicioso.exemplo", "", "127.0.0.1.nip.io:8001"):
    s, _, corpo = pede("/SESPA/2024/edital.pdf", host=host)
    check(s == 403 and b"%PDF" not in corpo, f"Host {host!r} (DNS rebinding): recusado")
s, _, _ = pede("/../" + raiz.name + "/SESPA/2024/edital.pdf")
check(s in (200, 404), "caminho com .. continua preso a pasta")

servidor.shutdown()
raise SystemExit(1 if falhas else 0)
