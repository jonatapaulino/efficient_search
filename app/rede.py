"""Protecao de rede: a coleta nao alcanca os servicos internos do sistema.

Sem isso, um link (ou um redirecionamento) para http://rabbitmq:15672,
http://flower:5555, http://host.docker.internal:5432 ou para o endereco de
metadados da nuvem (169.254.169.254) seria lido pelo worker, e o conteudo
iria para a pasta de arquivos ou para a tela "Testar". Vale para todo pedido
feito com http_client.new_client (crawl, downloads, coletas, anexos):

- nome: localhost, *.localhost, host.docker.internal, metadata.google.internal
  e nomes sem dominio (minio, postgres, rabbitmq...) ficam de fora;
- IP: a conexao e aberta no IP conferido, sem nova consulta de DNS entre
  conferir e conectar (um DNS que responde um IP publico na conferencia e um
  interno na conexao nao passa). Bloqueados: loopback, link-local (metadados),
  multicast, reservados, 0.0.0.0/8, IPv6 privado (fc00::/7), as redes do
  proprio container e o IP do host Docker;
- redes privadas comuns (10.x, 172.16-31.x, 192.168.x) continuam liberadas —
  podem ser a intranet de um orgao —, menos as redes do proprio container.

DESTINOS_PERMITIDOS (nomes, IPs ou redes CIDR separados por virgula) libera
destinos especificos, ex.: um portal na mesma maquina (127.0.0.1)."""
import ipaddress
import logging
import socket
import struct
import urllib.request
from functools import lru_cache
from typing import Iterable, Optional
from urllib.parse import urlparse

import httpcore
import httpx

from app import config, tls

log = logging.getLogger(__name__)

_NOMES_BLOQUEADOS = {"localhost", "host.docker.internal", "gateway.docker.internal", "metadata.google.internal"}
_REDES_SEMPRE_BLOQUEADAS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8",          # "esta rede": 0.0.0.0 e a propria maquina no Linux
    "100.100.100.200/32",  # metadados da Alibaba Cloud
    "fc00::/7",           # IPv6 privado (ULA): metadados da AWS (fd00:ec2::254), redes Docker IPv6
    "fec0::/10",          # IPv6 site-local (obsoleto)
))


class DestinoBloqueado(ValueError):
    """Pedido para um endereco interno (o proprio sistema ou a rede do Docker)."""


def _mensagem(host: str) -> str:
    return f"Endereço interno bloqueado por segurança: {host}"


def _normaliza(host: Optional[str]) -> str:
    return (host or "").strip().lower().rstrip(".").strip("[]")


def _ip_literal(host: str):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _resolve(host: str, porta: Optional[int] = None) -> list:
    """IPs do nome (lista vazia se nao resolve)."""
    try:
        infos = socket.getaddrinfo(host, porta, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    ips = []
    for info in infos:
        ip = _ip_literal(str(info[4][0]).split("%", 1)[0])
        if ip is not None and ip not in ips:
            ips.append(ip)
    return ips


def _rotas_diretas(linhas: Iterable[str]) -> list:
    """Redes ligadas direto as interfaces, lidas de /proc/net/route (sem a rota
    padrao e sem as rotas por gateway). Destino/mascara em hexa little-endian."""
    redes = []
    for linha in linhas:
        campos = linha.split()
        if len(campos) < 8 or campos[0] == "Iface":
            continue
        try:
            destino, flags, mascara = int(campos[1], 16), int(campos[3], 16), int(campos[7], 16)
        except ValueError:
            continue
        if flags & 0x2 or (destino == 0 and mascara == 0):  # RTF_GATEWAY / rota padrao
            continue
        rede = socket.inet_ntoa(struct.pack("<I", destino))
        redes.append(ipaddress.ip_network(f"{rede}/{bin(mascara).count('1')}", strict=False))
    return redes


@lru_cache(maxsize=1)
def redes_internas() -> tuple:
    """Redes do proprio container (onde vivem rabbitmq, postgres, flower,
    browserless...) e o IP do host Docker. No Linux: todas as redes da tabela de
    rotas (o container pode estar em mais de uma rede, de qualquer tamanho).
    Fora do Linux (desenvolvimento): a /16 do IP da maquina, se privado."""
    redes: list = []
    try:
        with open("/proc/net/route", encoding="ascii") as f:
            redes += _rotas_diretas(f)
    except OSError:
        try:
            ip = ipaddress.ip_address(socket.gethostbyname(socket.gethostname()))
            if ip.is_private and not ip.is_loopback:
                redes.append(ipaddress.ip_network(f"{ip}/16", strict=False))
        except (OSError, ValueError):
            pass
    for nome in ("host.docker.internal", "gateway.docker.internal"):
        redes += [ipaddress.ip_network(ip) for ip in _resolve(nome)]
    if redes:
        log.info("Rede interna bloqueada para a coleta: %s", ", ".join(map(str, redes)))
    return tuple(redes)


@lru_cache(maxsize=8)
def _permitidos(texto: str) -> tuple:
    nomes, redes = set(), []
    for item in (t.strip().lower() for t in texto.split(",")):
        if not item:
            continue
        try:
            redes.append(ipaddress.ip_network(item.strip("[]"), strict=False))
        except ValueError:
            nomes.add(item.rstrip("."))
    return frozenset(nomes), tuple(redes)


def _liberado(host: str = "", ip=None) -> bool:
    nomes, redes = _permitidos(config.DESTINOS_PERMITIDOS or "")
    if host and host in nomes:
        return True
    return ip is not None and any(ip.version == r.version and ip in r for r in redes)


def ip_bloqueado(ip) -> bool:
    """O IP e do proprio sistema/rede interna?"""
    if isinstance(ip, ipaddress.IPv6Address):
        embutido = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embutido is not None and ip_bloqueado(embutido):
            return True
    if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return True
    redes = _REDES_SEMPRE_BLOQUEADAS + redes_internas()
    return any(ip.version == r.version and ip in r for r in redes)


def checa_nome(host: Optional[str]) -> None:
    """DestinoBloqueado se o NOME (ou IP literal) e interno — sem consultar DNS."""
    h = _normaliza(host)
    if h and _liberado(h):
        return
    if not h or h in _NOMES_BLOQUEADOS or h.endswith(".localhost"):
        raise DestinoBloqueado(_mensagem(h or repr(host)))
    ip = _ip_literal(h)
    if ip is not None:
        if ip_bloqueado(ip) and not _liberado(ip=ip):
            raise DestinoBloqueado(_mensagem(h))
        return
    if "." not in h:
        raise DestinoBloqueado(_mensagem(h))  # nome sem dominio: minio, postgres, rabbitmq...


def checa_url(url: str) -> None:
    """DestinoBloqueado se a URL aponta para o proprio sistema/rede interna
    (nome e IPs resolvidos). Nome que nao resolve passa: o pedido falha com
    erro de rede."""
    host = _normaliza(urlparse(url).hostname)
    checa_nome(host)
    if _liberado(host) or _ip_literal(host) is not None:
        return
    for ip in _resolve(host):
        if ip_bloqueado(ip) and not _liberado(ip=ip):
            raise DestinoBloqueado(_mensagem(f"{host} ({ip})"))


def _ips_conferidos(host, port) -> list:
    """Os IPs de `host`, ja conferidos (DestinoBloqueado se algum e interno)."""
    h = _normaliza(host)
    checa_nome(h)
    ips = _resolve(h, port)
    if not ips:
        raise httpcore.ConnectError(f"não consegui resolver o nome {h}")
    if not _liberado(h):
        for ip in ips:
            if ip_bloqueado(ip) and not _liberado(ip=ip):
                raise DestinoBloqueado(_mensagem(f"{h} ({ip})"))
    return ips


def abre_conferido(host: str, porta: int, prazo: float = 10.0) -> socket.socket:
    """Socket TCP para `host` aberto no IP conferido — para o que nao passa
    pelo httpx (a leitura do certificado do site, em app/tls.py)."""
    ultimo: Optional[Exception] = None
    for ip in _ips_conferidos(host, porta):
        try:
            return socket.create_connection((str(ip), porta), timeout=prazo)
        except OSError as e:
            ultimo = e
    raise ultimo


class _RedeSegura(httpcore.SyncBackend):
    """Abre a conexao TCP no IP conferido (o TLS continua usando o nome)."""

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        ips = _ips_conferidos(host, port)
        ultimo: Optional[Exception] = None
        for ip in ips:
            try:
                return super().connect_tcp(str(ip), port, timeout=timeout, local_address=local_address,
                                           socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                ultimo = e
        raise ultimo


class TransporteSeguro(httpx.HTTPTransport):
    """HTTPTransport do httpx com a conexao passando por _RedeSegura e o TLS
    de app/tls.py (certificado sempre conferido)."""

    def __init__(self, **kw):
        kw.setdefault("verify", tls.contexto())
        super().__init__(**kw)
        self._pool._network_backend = _RedeSegura()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return super().handle_request(request)
        except httpx.ConnectError as exc:
            # o site nao mandou a cadeia inteira do certificado: busca o que
            # falta (conferindo ate uma raiz ja confiavel) e tenta mais uma vez.
            # A falha foi na abertura da conexao: nada do pedido chegou a sair.
            if not tls.falta_emissor(exc):
                raise
            host = request.url.raw_host.decode("ascii", "ignore")
            if not tls.completa_cadeia(host, request.url.port or 443, abre_conferido):
                raise
        return super().handle_request(request)


def proxy_do_ambiente() -> bool:
    """HTTP(S)_PROXY/ALL_PROXY no ambiente (o httpx usaria o proxy)."""
    p = urllib.request.getproxies()
    return any(p.get(k) for k in ("http", "https", "all"))


def confere_pedido(request: httpx.Request) -> None:
    """Gancho de pedido para quando ha proxy (o IP final e resolvido pelo
    proxy): confere o nome e os IPs do destino a cada pedido/redirecionamento."""
    checa_url(str(request.url))


# ---------------------------------------------------------- Chrome headless
# O Browserless roda num container e abre as paginas com o Chrome: os pedidos
# que a PROPRIA pagina faz (scripts, imagens, fetch, redirecionamentos) nao
# passam pelo transporte acima. Estes padroes (regex do JavaScript, conferidos
# pelo Browserless em cada pedido do Chrome — a URL ja vem normalizada pelo
# Chrome, IP sempre com pontos) recusam os mesmos destinos: nomes internos, IP
# literal de loopback/link-local e as redes do proprio sistema. Um nome publico
# que resolve para IP interno nao e pego aqui — por isso o Browserless tambem
# fica numa rede propria no docker-compose.
_HOST = r"^[a-z][a-z0-9+.-]*://(?:[^/?#@]*@)?"
_FIM_HOST = r"\.?(?::\d+)?(?:[/?#]|$)"
_PADROES_FIXOS_CHROME = (
    _HOST + r"\[",  # qualquer IPv6 literal
    _HOST + r"[^/?#:.]+" + _FIM_HOST,  # nome sem dominio (localhost, rabbitmq, flower...)
    _HOST + r"[^/?#:]*\.(?:localhost|internal)" + _FIM_HOST,
    _HOST + r"(?:0|127)\.",
    _HOST + r"169\.254\.",
)


def _padroes_da_rede(rede) -> list:
    """Regex dos IPs de uma rede IPv4, em prefixos de octetos inteiros (uma /20
    vira 16 prefixos /24)."""
    if rede.version != 4 or rede.prefixlen == 0:
        return []
    alvo = -(-rede.prefixlen // 8) * 8  # arredonda para cima: /20 -> /24
    subredes = [rede] if alvo == rede.prefixlen else list(rede.subnets(new_prefix=alvo))[:256]
    padroes = []
    for s in subredes:
        octetos = str(s.network_address).split(".")[: alvo // 8]
        fim = _FIM_HOST if alvo == 32 else r"\."
        padroes.append(_HOST + r"\.".join(octetos) + fim)
    return padroes


def padroes_chrome() -> list:
    """Padroes para o rejectRequestPattern do Browserless."""
    padroes = list(_PADROES_FIXOS_CHROME)
    for rede in redes_internas():
        padroes += _padroes_da_rede(rede)
    return padroes
