"""Protecao do painel contra pedidos forjados por OUTROS sites.

O painel nao tem login: quem alcanca a porta 8000 (no proprio computador, pelo
tunel SSH ou pela rede, com PAINEL_BIND=0.0.0.0) manda nele. Sem esta camada,
qualquer pagina aberta no navegador de quem usa o painel podia mandar pedidos
para http://localhost:8000 (o navegador entrega, mesmo sem ler a resposta) —
iniciar coletas, trocar o e-mail de aviso, enviar pastas ao Drive. Duas regras:

1. Host conhecido (todo pedido): IP, 'localhost' ou um nome de PAINEL_HOSTS.
   Um site que faz o proprio nome apontar para 127.0.0.1 (DNS rebinding) chega
   com o nome dele no Host e e recusado.
2. Pedidos que mudam algo (POST/PUT/PATCH/DELETE) vindos de navegador precisam
   ser da mesma origem do painel: Origin igual ao Host (ou um nome de
   PAINEL_HOSTS) ou, sem Origin, Sec-Fetch-Site 'same-origin'/'none'. Sem
   nenhum dos dois cabecalhos nao e navegador (curl, scripts): passa.
"""
import ipaddress
import json
import logging
from urllib.parse import urlsplit

from app import config

log = logging.getLogger(__name__)

METODOS_SEGUROS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_PORTA_PADRAO = {"http": 80, "https": 443}


def _host_porta(netloc: str) -> tuple[str, int | None] | None:
    """'Localhost:8000' -> ('localhost', 8000); '[::1]' -> ('::1', None).
    None = cabecalho invalido."""
    try:
        p = urlsplit("//" + netloc.strip())
        nome, porta = p.hostname, p.port
    except ValueError:
        return None
    if not nome:
        return None
    return nome.rstrip(".").lower(), porta


def _eh_ip(nome: str) -> bool:
    try:
        ipaddress.ip_address(nome)
        return True
    except ValueError:
        return False


def host_confiavel(nome: str) -> bool:
    if "*" in config.PAINEL_HOSTS:
        return True
    return (
        _eh_ip(nome)
        or nome == "localhost"
        or nome.endswith(".localhost")  # sempre o proprio computador (RFC 6761)
        or nome in config.PAINEL_HOSTS
    )


def _origem_ok(origin: str, host: tuple[str, int | None] | None) -> bool:
    try:
        o = urlsplit(origin.strip())
        o_nome, o_porta = (o.hostname or "").rstrip(".").lower(), o.port
    except ValueError:
        return False
    if o.scheme not in _PORTA_PADRAO or not o_nome:
        return False  # inclui 'null' (iframe isolado, arquivo local)
    if o_nome in config.PAINEL_HOSTS:
        return True  # nome publicado de proposito (proxy pode trocar o Host)
    if host is None:
        return False
    h_nome, h_porta = host
    if o_porta is None:
        o_porta = _PORTA_PADRAO[o.scheme]
    if h_porta is None:
        # Host sem porta: 80 ou 443 (o esquema real se perde num proxy com TLS)
        return o_nome == h_nome and o_porta in (80, 443)
    return o_nome == h_nome and o_porta == h_porta


def motivo_recusa(metodo: str, cabecalhos: dict[str, str]) -> str | None:
    """None = pode seguir; senao, a explicacao para quem esta no painel.
    `cabecalhos` com nomes em minusculas."""
    host_bruto = cabecalhos.get("host")
    host = _host_porta(host_bruto) if host_bruto else None
    if host_bruto is not None and (host is None or not host_confiavel(host[0])):
        nome = host[0] if host else host_bruto[:100]
        return (f"Endereço '{nome}' não autorizado para o painel. Se é assim que você o abre, "
                f"adicione PAINEL_HOSTS={nome} no .env e reinicie (docker compose up -d).")
    if metodo.upper() in METODOS_SEGUROS:
        return None
    origin = cabecalhos.get("origin")
    if origin is not None:
        if _origem_ok(origin, host):
            return None
        return ("Pedido recusado: veio de outra página/site, não do painel. "
                "Abra o painel pelo endereço dele e repita.")
    site = (cabecalhos.get("sec-fetch-site") or "").lower()
    if site and site not in ("same-origin", "none"):
        return "Pedido recusado: veio de outra página/site, não do painel."
    return None


class ProtecaoDeOrigem:
    """Middleware ASGI (puro: nao mexe no corpo nem no streaming das respostas)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        cab: dict[str, str] = {}
        for k, v in scope.get("headers") or ():
            cab.setdefault(k.decode("latin-1").lower(), v.decode("latin-1"))
        motivo = motivo_recusa(scope.get("method", "GET"), cab)
        if motivo is None:
            return await self.app(scope, receive, send)
        log.warning("Pedido recusado (%s %s, host=%s, origin=%s): %s", scope.get("method"),
                    scope.get("path"), cab.get("host"), cab.get("origin"), motivo)
        corpo = json.dumps({"detail": motivo}, ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": 403, "headers": [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(corpo)).encode()),
            (b"x-content-type-options", b"nosniff"),
        ]})
        await send({"type": "http.response.body", "body": corpo})
