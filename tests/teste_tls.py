"""TLS da coleta (app/tls.py): o certificado e sempre conferido. Um site que
nao manda o certificado intermediario (cadeia incompleta) passa a funcionar —
o intermediario e buscado no endereco que o certificado indica e so e aceito
se fecha a cadeia ate uma raiz ja confiavel; certificado de autoridade
desconhecida, vencido, de outro nome ou com intermediario falso continua
recusado. Tudo local: uma autoridade certificadora de teste, sem internet."""
import datetime
import http.server
import ipaddress
import os
import ssl
import tempfile
import threading

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import AuthorityInformationAccessOID, ExtendedKeyUsageOID, NameOID

from app import config, http_client, rede, tls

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


PASTA = tempfile.mkdtemp(prefix="tls-teste-")
AGORA = datetime.datetime.now(datetime.timezone.utc)
DIA = datetime.timedelta(days=1)


def _nome(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn), x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Teste")])


def autoridade(cn: str, emissor=None, aia: str | None = None, abaixo: int = 0):
    """(certificado, chave) de uma autoridade: raiz (sem emissor) ou
    intermediaria. `abaixo`: quantas intermediarias ela pode ter abaixo dela."""
    chave = ec.generate_private_key(ec.SECP256R1())
    cert_emissor, chave_emissor = emissor or (None, chave)
    b = (x509.CertificateBuilder()
         .subject_name(_nome(cn))
         .issuer_name(cert_emissor.subject if cert_emissor else _nome(cn))
         .public_key(chave.public_key())
         .serial_number(x509.random_serial_number())
         .not_valid_before(AGORA - DIA).not_valid_after(AGORA + 30 * DIA)
         .add_extension(x509.BasicConstraints(ca=True, path_length=None if emissor is None else abaixo), critical=True)
         .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                      key_encipherment=False, data_encipherment=False, key_agreement=False,
                                      encipher_only=False, decipher_only=False), critical=True)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(chave.public_key()), critical=False))
    if cert_emissor is not None:
        b = b.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(chave_emissor.public_key()), critical=False)
    if aia:
        b = b.add_extension(x509.AuthorityInformationAccess([x509.AccessDescription(
            AuthorityInformationAccessOID.CA_ISSUERS, x509.UniformResourceIdentifier(aia))]), critical=False)
    return b.sign(chave_emissor, hashes.SHA256()), chave


def do_site(emissor, aia: str | None = None, ip: str = "127.0.0.1", vencido: bool = False):
    """(certificado, chave) de um site, assinado por `emissor`. `aia`: o
    endereco onde o certificado diz que esta o do emissor."""
    cert_emissor, chave_emissor = emissor
    chave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ini, fim = (AGORA - 10 * DIA, AGORA - 2 * DIA) if vencido else (AGORA - DIA, AGORA + 10 * DIA)
    b = (x509.CertificateBuilder()
         .subject_name(_nome("site de teste"))
         .issuer_name(cert_emissor.subject)
         .public_key(chave.public_key())
         .serial_number(x509.random_serial_number())
         .not_valid_before(ini).not_valid_after(fim)
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True, key_cert_sign=False, crl_sign=False,
                                      content_commitment=False, data_encipherment=False, key_agreement=False,
                                      encipher_only=False, decipher_only=False), critical=True)
         .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
         .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]), critical=False)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(chave.public_key()), critical=False)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(chave_emissor.public_key()), critical=False))
    if aia:
        b = b.add_extension(x509.AuthorityInformationAccess([x509.AccessDescription(
            AuthorityInformationAccessOID.CA_ISSUERS, x509.UniformResourceIdentifier(aia))]), critical=False)
    return b.sign(chave_emissor, hashes.SHA256()), chave


def pem(cert) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def der(cert) -> bytes:
    return cert.public_bytes(serialization.Encoding.DER)


# ---------- servidor dos certificados intermediarios (o "AIA") ----------
ARQUIVOS: dict[str, bytes] = {}
buscas: list[str] = []


class Aia(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        buscas.append(self.path)
        corpo = ARQUIVOS.get(self.path)
        self.send_response(200 if corpo is not None else 404)
        self.send_header("Content-Length", str(len(corpo or b"")))
        self.end_headers()
        self.wfile.write(corpo or b"")

    def log_message(self, *a):
        pass


aia_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Aia)
threading.Thread(target=aia_srv.serve_forever, daemon=True).start()
AIA = f"http://127.0.0.1:{aia_srv.server_port}"


class _Ola(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


class _Quieto(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # aperto de mao recusado pelo cliente: e o que o teste provoca


n_sites = [0]


def site(certs: list, chave, cifras: str | None = None) -> str:
    """Sobe um site https que apresenta `certs` (o dele primeiro). Devolve o endereco."""
    n_sites[0] += 1
    arq = os.path.join(PASTA, f"site{n_sites[0]}.pem")
    with open(arq, "wb") as f:
        f.write(chave.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                    serialization.NoEncryption()))
        for c in certs:
            f.write(pem(c))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(arq)
    if cifras:
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers(cifras)
    srv = _Quieto(("127.0.0.1", 0), _Ola)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"https://127.0.0.1:{srv.server_port}/"


def zera():
    """Contexto e memoria novos, como num processo recem-iniciado."""
    tls._ctx = None
    tls._estado.clear()
    buscas.clear()


def pede(url: str):
    with http_client.new_client(timeout=10) as c:
        return c.get(url)


# ---------- as autoridades ----------
RAIZ = autoridade("Raiz de Teste")
INTER = autoridade("Intermediaria de Teste", RAIZ)
RAIZ_FALSA = autoridade("Raiz Desconhecida")
INTER_FALSA = autoridade("Intermediaria Falsa", RAIZ_FALSA)
ARQUIVOS["/inter.crt"] = der(INTER[0])
ARQUIVOS["/inter.pem"] = pem(INTER[0])
ARQUIVOS["/falsa.crt"] = der(INTER_FALSA[0])
ARQUIVOS["/raiz-falsa.crt"] = der(RAIZ_FALSA[0])
ARQUIVOS["/lixo.crt"] = b"isto nao e um certificado"

raiz_pem = os.path.join(PASTA, "raiz.pem")
with open(raiz_pem, "wb") as f:
    f.write(pem(RAIZ[0]))
os.environ["SSL_CERT_FILE"] = raiz_pem  # o sistema confia so na raiz de teste
config.DESTINOS_PERMITIDOS = "127.0.0.1"
config.TLS_COMPLETA_CADEIA = True
config.TLS_CIFRAS_ANTIGAS = True

# ---------- 1. cadeia completa: funciona sem buscar nada ----------
zera()
folha, chave = do_site(INTER, f"{AIA}/inter.crt")
r = pede(site([folha, INTER[0]], chave))
check(r.status_code == 200 and r.text == "ok" and buscas == [], f"site que manda a cadeia inteira: ok, sem busca ({buscas})")

# ---------- 2. cadeia incompleta: busca o intermediario, confere e segue ----------
zera()
incompleto = site([folha], chave)
r = pede(incompleto)
check(r.status_code == 200 and buscas == ["/inter.crt"], f"site que nao manda o intermediario: buscado e aceito ({buscas})")
r = pede(incompleto)
check(r.status_code == 200 and buscas == ["/inter.crt"], "pedidos seguintes nao buscam de novo")
outra_folha, outra_chave = do_site(INTER, f"{AIA}/inter.crt")
r = pede(site([outra_folha], outra_chave))
check(r.status_code == 200 and buscas == ["/inter.crt"], "outro site da mesma autoridade aproveita o intermediario ja conferido")

zera()
f2, k2 = do_site(INTER, f"{AIA}/inter.pem")
check(pede(site([f2], k2)).status_code == 200, "intermediario publicado em PEM tambem serve")

# cadeia de dois niveis: o que o site mandou e aproveitado; so o que falta e buscado
NIVEL1 = autoridade("Intermediaria Nivel 1", RAIZ, abaixo=1)
NIVEL2 = autoridade("Intermediaria Nivel 2", NIVEL1, aia=f"{AIA}/nivel1.crt")
ARQUIVOS["/nivel1.crt"] = der(NIVEL1[0])
ARQUIVOS["/nivel2.crt"] = der(NIVEL2[0])
fn, kn = do_site(NIVEL2, f"{AIA}/nivel2.crt")
zera()
r = pede(site([fn, NIVEL2[0]], kn))
check(r.status_code == 200 and buscas == ["/nivel1.crt"],
      f"site manda parte da cadeia: so o certificado que falta e buscado ({buscas})")
zera()
r = pede(site([fn], kn))
check(r.status_code == 200 and buscas == ["/nivel2.crt", "/nivel1.crt"], f"faltam dois niveis: busca os dois, em ordem ({buscas})")

# com a correcao desligada, o comportamento e o de antes
zera()
config.TLS_COMPLETA_CADEIA = False
e = erro_de(lambda: pede(incompleto))
check(isinstance(e, httpx.ConnectError) and "CERTIFICATE_VERIFY_FAILED" in str(e) and buscas == [],
      f"TLS_COMPLETA_CADEIA=false: recusa como antes, sem buscar ({type(e).__name__})")
config.TLS_COMPLETA_CADEIA = True

# ---------- 3. o que continua recusado ----------
# autoridade desconhecida, com o "intermediario" oferecido pelo proprio site
zera()
f3, k3 = do_site(INTER_FALSA, f"{AIA}/falsa.crt")
e = erro_de(lambda: pede(site([f3], k3)))
check(isinstance(e, httpx.ConnectError) and "CERTIFICATE_VERIFY_FAILED" in str(e),
      f"intermediario que nao leva a uma raiz confiavel: recusado ({type(e).__name__})")
check(len(tls.contexto().get_ca_certs()) == 1, "o intermediario falso NAO entrou no armazem de certificados")
e = erro_de(lambda: pede(site([folha], chave)))  # um site honesto, logo depois, continua funcionando
check(e is None, "depois da tentativa falsa, um site valido segue funcionando")

# o site aponta, como "emissor", um certificado autoassinado dele mesmo
zera()
f4, k4 = do_site(RAIZ_FALSA, f"{AIA}/raiz-falsa.crt")
e = erro_de(lambda: pede(site([f4], k4)))
check(isinstance(e, httpx.ConnectError), "raiz desconhecida oferecida pelo site: recusada")
check(len(tls.contexto().get_ca_certs()) == 1, "certificado autoassinado nunca entra no armazem")

# vencido (com cadeia incompleta: a busca nao pode "consertar" a validade)
zera()
f5, k5 = do_site(INTER, f"{AIA}/inter.crt", vencido=True)
e = erro_de(lambda: pede(site([f5], k5)))
check(isinstance(e, httpx.ConnectError) and "CERTIFICATE_VERIFY_FAILED" in str(e), "certificado vencido: recusado")
check(len(tls.contexto().get_ca_certs()) == 1, "cadeia de certificado vencido nao e guardada")

# certificado de outro endereco
zera()
f6, k6 = do_site(INTER, f"{AIA}/inter.crt", ip="10.9.8.7")
e = erro_de(lambda: pede(site([f6], k6)))
check(isinstance(e, httpx.ConnectError), "certificado emitido para outro endereco: recusado")
zera()
e = erro_de(lambda: pede(site([f6, INTER[0]], k6)))
check(isinstance(e, httpx.ConnectError) and buscas == [], "idem com a cadeia completa: recusado, sem busca")

# sem endereco do emissor / endereco que nao responde / resposta que nao e certificado
for caso, aia in (("sem endereco do emissor no certificado", None), ("endereco do emissor nao existe", f"{AIA}/sumiu.crt"),
                  ("endereco do emissor devolve lixo", f"{AIA}/lixo.crt"), ("endereco do emissor nao e http", "ldap://x/y")):
    zera()
    f7, k7 = do_site(INTER, aia)
    e = erro_de(lambda: pede(site([f7], k7)))
    check(isinstance(e, httpx.ConnectError) and "CERTIFICATE_VERIFY_FAILED" in str(e), f"{caso}: recusado, com o erro original")

# o endereco do emissor vem do site: nao pode servir para alcancar a rede interna
zera()
f8, k8 = do_site(INTER, f"http://localhost:{aia_srv.server_port}/inter.crt")  # localhost nao esta liberado; 127.0.0.1 sim
e = erro_de(lambda: pede(site([f8], k8)))
check(isinstance(e, httpx.ConnectError) and buscas == [], f"endereco interno como 'emissor': nao e acessado ({buscas})")

# nao insiste: um site com cadeia que nao fecha nao gera uma busca por pedido
zera()
f9, k9 = do_site(INTER, f"{AIA}/sumiu.crt")
ruim = site([f9], k9)
for _ in range(3):
    erro_de(lambda: pede(ruim))
check(buscas == ["/sumiu.crt"], f"falha de busca e lembrada por um tempo (3 pedidos, {len(buscas)} busca)")

# ---------- 4. deteccao do erro ----------
check(tls.falta_emissor(ssl.SSLCertVerificationError("x")) is False, "erro de verificacao sem codigo: nao e 'falta emissor'")
for codigo, quer in ((20, True), (21, True), (2, True), (10, False), (18, False), (19, False), (62, False)):
    ex = ssl.SSLCertVerificationError("x")
    ex.verify_code = codigo
    embrulhado = httpx.ConnectError("falhou")
    embrulhado.__cause__ = ex
    check(tls.falta_emissor(embrulhado) is quer, f"codigo {codigo} do OpenSSL: {'busca o emissor' if quer else 'nao busca'}")
check(tls.falta_emissor(httpx.ConnectError("conexao recusada")) is False, "erro de conexao comum: nao busca")

# ---------- 5. servidor antigo: so troca de chave RSA ----------
zera()
antigo = site([folha, INTER[0]], chave, cifras="AES256-GCM-SHA384")
check(pede(antigo).status_code == 200, "servidor que so aceita RSA+AES-GCM (TLS 1.2): conecta, com o certificado conferido")
zera()
config.TLS_CIFRAS_ANTIGAS = False
e = erro_de(lambda: pede(antigo))
check(isinstance(e, httpx.ConnectError) and "CERTIFICATE_VERIFY_FAILED" not in str(e),
      f"TLS_CIFRAS_ANTIGAS=false: o aperto de mao falha como antes ({str(e)[:60]})")
config.TLS_CIFRAS_ANTIGAS = True
zera()
f10, k10 = do_site(INTER_FALSA)
e = erro_de(lambda: pede(site([f10, INTER_FALSA[0]], k10, cifras="AES256-GCM-SHA384")))
check(isinstance(e, httpx.ConnectError) and "CERTIFICATE_VERIFY_FAILED" in str(e),
      "servidor antigo com certificado de autoridade desconhecida: recusado do mesmo jeito")

# ---------- 6. o contexto ----------
zera()
ctx = tls.contexto()
check(ctx is tls.contexto(), "um contexto por processo (o que foi aprendido vale para os pedidos seguintes)")
check(ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname, "verificacao do certificado e do nome sempre ligadas")
check(not ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN, "cadeia parcial nao basta: tem de chegar a uma raiz")
check(isinstance(rede.TransporteSeguro()._pool._ssl_context, ssl.SSLContext)
      and rede.TransporteSeguro()._pool._ssl_context is ctx, "o transporte da coleta usa esse contexto")

aia_srv.shutdown()
raise SystemExit(1 if falhas else 0)
