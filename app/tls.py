"""TLS da coleta: o certificado do site e SEMPRE conferido.

Dois ajustes, os mesmos que os navegadores fazem — sem eles ha sites oficiais
que abrem no navegador e falham aqui:

1. Cifras RSA+AES-GCM como ultimo recurso (TLS_CIFRAS_ANTIGAS). Ha servidor
   antigo que so aceita essa troca de chave; o padrao do Python a deixa de fora
   e a conexao cai antes de comecar ("handshake failure"). As cifras modernas
   continuam na frente: so muda para quem nao oferece outra.

2. Cadeia incompleta (TLS_COMPLETA_CADEIA). Ha servidor que manda o proprio
   certificado sem o intermediario que o liga a autoridade raiz; o navegador
   busca o que falta no endereco escrito no proprio certificado ("AIA") e o
   Python nao ("unable to get local issuer certificate"). Aqui:
   - le o certificado do site numa conexao a parte, em que nada e enviado;
   - baixa o intermediario no endereco indicado, pelo cliente protegido da
     coleta (o endereco vem do site: nao pode apontar para a rede interna);
   - confere a cadeia inteira (assinaturas, validade, nome do site) ate uma
     raiz em que o sistema JA confia — so entao o intermediario e guardado.
   Nenhuma raiz nova passa a valer e certificado autoassinado nunca entra: um
   site com certificado invalido, vencido ou de outra autoridade continua
   recusado.

Com proxy (PROXY_POOL/HTTPS_PROXY) so o ajuste 1 vale."""
import ipaddress
import logging
import socket
import ssl
import threading
import time
import warnings
from typing import Callable, Optional

import httpx

from app import config

log = logging.getLogger(__name__)

# padrao do Python 3.12 + RSA+AESGCM no fim da fila
_CIFRAS = ("@SECLEVEL=2:ECDH+AESGCM:ECDH+CHACHA20:ECDH+AES:DHE+AES:RSA+AESGCM:"
           "!aNULL:!eNULL:!aDSS:!SHA1:!AESCCM")
# erros do OpenSSL que querem dizer "falta um certificado da cadeia"
_FALTA_EMISSOR = (2, 20, 21)
_ESPERA_S = 600.0  # nova tentativa para o mesmo site (o resultado vale por esse tempo)
_NIVEIS = 4  # intermediarios seguidos, no maximo
_CERT_MAX = 256 * 1024
_PRAZO_S = 10.0

_trava = threading.Lock()  # contexto e armazem de certificados
_trava_busca = threading.Lock()  # uma busca de intermediario por vez
_ctx: Optional[ssl.SSLContext] = None
_raizes_der: list[bytes] = []
_estado: dict[tuple[str, int], tuple[float, bool]] = {}
_local = threading.local()


def contexto() -> ssl.SSLContext:
    """O contexto TLS de todos os pedidos da coleta (um por processo: o
    intermediario aprendido num pedido vale para os seguintes)."""
    global _ctx
    with _trava:
        if _ctx is None:
            ctx = httpx.create_ssl_context()  # raizes do certifi (ou SSL_CERT_FILE/SSL_CERT_DIR)
            if config.TLS_CIFRAS_ANTIGAS:
                try:
                    ctx.set_ciphers(_CIFRAS)
                except ssl.SSLError as exc:
                    log.warning("TLS: nao consegui ligar as cifras antigas (%s) — segue com o padrao", exc)
            # um intermediario guardado so serve de elo: a cadeia tem de chegar a uma raiz
            ctx.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
            _raizes_der[:] = ctx.get_ca_certs(binary_form=True)
            _ctx = ctx
        return _ctx


def falta_emissor(exc: Optional[BaseException]) -> bool:
    """A conexao falhou porque o site nao mandou a cadeia inteira?"""
    vistos = set()
    while exc is not None and id(exc) not in vistos:
        vistos.add(id(exc))
        if isinstance(exc, ssl.SSLCertVerificationError):
            return getattr(exc, "verify_code", None) in _FALTA_EMISSOR
        exc = exc.__cause__ or exc.__context__
    return False


def completa_cadeia(host: str, porta: int, abre: Callable[[str, int, float], socket.socket]) -> bool:
    """Busca e guarda o(s) intermediario(s) que o site nao mandou. True = o
    armazem ganhou o que faltava (vale repetir o pedido). `abre(host, porta,
    prazo)` devolve um socket TCP ja no IP conferido (app/rede.py)."""
    if not config.TLS_COMPLETA_CADEIA or getattr(_local, "buscando", False):
        return False  # desligado, ou ja dentro de uma busca (o download do intermediario)
    chave = (host.lower(), porta)
    with _trava_busca:  # quem esperou aproveita o resultado de quem buscou
        feito = _estado.get(chave)
        if feito and feito[0] + _ESPERA_S > time.monotonic():
            return feito[1]
        _local.buscando = True
        try:
            ok = _completa(host, porta, abre)
        except Exception as exc:  # rede, certificado ilegivel, cadeia invalida...
            log.info("TLS %s: cadeia incompleta e nao consegui completar (%s: %s)", host, type(exc).__name__, exc)
            ok = False
        finally:
            _local.buscando = False
        _estado[chave] = (time.monotonic(), ok)
        return ok


def _enviados(host: str, porta: int, abre) -> list:
    """Os certificados que o site apresenta, o dele primeiro. A conexao e so
    para ler o certificado: nenhum dado e enviado por ela, e o que vier so e
    aproveitado depois de conferido (_valida)."""
    from cryptography import x509

    sonda = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    sonda.check_hostname = False
    sonda.verify_mode = ssl.CERT_NONE
    if config.TLS_CIFRAS_ANTIGAS:
        try:
            sonda.set_ciphers(_CIFRAS)
        except ssl.SSLError:
            pass
    bruto = abre(host, porta, _PRAZO_S)
    try:
        with sonda.wrap_socket(bruto, server_hostname=host) as s:
            ders = [s.getpeercert(binary_form=True)]
            try:  # o resto do que o site mandou (publico so a partir do Python 3.13)
                if hasattr(s, "get_unverified_chain"):
                    extras = list(s.get_unverified_chain() or [])
                else:
                    der = getattr(ssl._ssl, "ENCODING_DER", 2)
                    extras = [c.public_bytes(der) for c in s._sslobj.get_unverified_chain() or []]
                ders += [d for d in extras[1:] if isinstance(d, bytes)]
            except Exception as exc:  # sem eles, o que faltar e buscado pelo endereco do certificado
                log.debug("TLS %s: nao li a cadeia enviada (%s)", host, exc)
    finally:
        try:
            bruto.close()
        except OSError:
            pass
    return [x509.load_der_x509_certificate(d) for d in ders if d]


def _certificados(dados: bytes) -> list:
    """Certificado(s) de um arquivo .crt/.cer/.pem/.p7c."""
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import pkcs7

    if b"-----BEGIN CERTIFICATE-----" in dados:
        return list(x509.load_pem_x509_certificates(dados))
    try:
        return [x509.load_der_x509_certificate(dados)]
    except ValueError:
        pass
    for leitor in (pkcs7.load_der_pkcs7_certificates, pkcs7.load_pem_pkcs7_certificates):
        try:
            return list(leitor(dados))
        except ValueError:
            continue
    return []


def _baixa_emissor(cert):
    """O certificado de quem assinou `cert`, no endereco que o proprio `cert` indica."""
    from cryptography import x509
    from cryptography.x509.oid import AuthorityInformationAccessOID

    from app import http_client  # aqui: http_client importa rede, que importa este modulo

    try:
        aia = cert.extensions.get_extension_for_class(x509.AuthorityInformationAccess).value
    except x509.ExtensionNotFound:
        return None
    urls = [d.access_location.value for d in aia
            if d.access_method == AuthorityInformationAccessOID.CA_ISSUERS
            and isinstance(d.access_location, x509.UniformResourceIdentifier)]
    for url in urls[:3]:
        if not url.lower().startswith(("http://", "https://")):
            continue
        try:
            with http_client.new_client(timeout=_PRAZO_S) as c:
                _resp, corpo = http_client.get(c, url, limite=_CERT_MAX)
            candidatos = _certificados(corpo)
        except Exception as exc:
            log.info("TLS: nao baixei o intermediario de %s (%s)", url, exc)
            continue
        for cand in candidatos:
            if cand.subject == cert.issuer:
                return cand
    return None


def _raizes() -> list:
    from cryptography import x509

    raizes = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # raiz antiga fora da norma: aviso a cada leitura
        for der in _raizes_der:
            try:
                raizes.append(x509.load_der_x509_certificate(der))
            except ValueError:
                continue  # codificacao que a biblioteca nao le
    return raizes


def _valida(folha, intermediarios: list, raizes: list, host: str) -> None:
    """Sobe excecao se a cadeia folha -> intermediarios nao fecha, valida para
    `host`, numa das raizes em que o sistema ja confia."""
    from cryptography import x509
    from cryptography.x509.verification import PolicyBuilder, Store

    try:
        nome = x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        nome = x509.DNSName(host)
    PolicyBuilder().store(Store(raizes)).build_server_verifier(nome).verify(folha, intermediarios)


def _completa(host: str, porta: int, abre) -> bool:
    from cryptography.hazmat.primitives.serialization import Encoding

    ctx = contexto()
    enviados = _enviados(host, porta, abre)
    if not enviados:
        return False
    raizes = _raizes()
    if not raizes:
        return False
    assuntos_raiz = {r.subject for r in raizes}
    folha, outros = enviados[0], list(enviados[1:])
    novos, atual = [], folha
    for _ in range(_NIVEIS):
        if atual.issuer in assuntos_raiz:
            break
        emissor = next((c for c in outros if c.subject == atual.issuer and c is not atual), None)
        if emissor is None:
            emissor = _baixa_emissor(atual)
            if emissor is None:
                return False
            outros.append(emissor)
            novos.append(emissor)
        atual = emissor
    novos = [c for c in novos if c.subject != c.issuer]  # autoassinado nunca entra
    if not novos:
        return False  # nao faltava intermediario: o problema e outro
    _valida(folha, outros, raizes, host)
    with _trava:
        for c in novos:
            ctx.load_verify_locations(cadata=c.public_bytes(Encoding.DER))
    log.info("TLS %s: o site nao manda a cadeia inteira — intermediario(s) buscado(s) e conferido(s): %s",
             host, "; ".join(c.subject.rfc4514_string() for c in novos))
    return True
