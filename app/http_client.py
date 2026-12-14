import logging
import random
import re

import httpx

from app import config, rede, tls

log = logging.getLogger(__name__)

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
]

JS_APP_MARKERS = ('id="app"', 'id="root"', "__NEXT_DATA__", "ng-app", "data-reactroot")


class RespostaGrande(ValueError):
    """A pagina/resposta passou de RESPOSTA_MAX_BYTES (nao adianta repetir)."""


def _proxy() -> str | None:
    return random.choice(config.PROXY_POOL) if config.PROXY_POOL else None


def new_client(interno: bool = False, **kwargs) -> httpx.Client:
    """Cliente HTTP da coleta. Todo destino passa pela protecao de rede
    (app/rede.py): servicos internos, localhost e metadados da nuvem ficam de
    fora — tambem nos redirecionamentos. interno=True so para os servicos do
    proprio sistema (Browserless)."""
    kwargs.setdefault("timeout", config.HTTP_TIMEOUT_SECONDS)
    proxy = _proxy()
    if not interno:
        if proxy or rede.proxy_do_ambiente():
            # com proxy o IP final e resolvido por ele: confere nome e DNS a
            # cada pedido (inclusive redirecionamento)
            ganchos = {k: list(v) for k, v in (kwargs.pop("event_hooks", None) or {}).items()}
            ganchos.setdefault("request", []).insert(0, rede.confere_pedido)
            kwargs["event_hooks"] = ganchos
            kwargs.setdefault("verify", tls.contexto())
        else:
            # sem proxy: a conexao abre no IP conferido (sem brecha de DNS)
            kwargs.setdefault("transport", rede.TransporteSeguro())
    return httpx.Client(
        proxy=proxy,
        follow_redirects=True,
        headers={"User-Agent": random.choice(USER_AGENTS)},
        **kwargs,
    )


def _texto_grande(limite: int, url) -> str:
    return (f"a resposta de {url} passou de {limite // (1024 * 1024)} MB (RESPOSTA_MAX_BYTES) — "
            f"página grande demais para ler")


def le_com_teto(resp: httpx.Response, limite: int | None = None, url: str | None = None) -> bytes:
    """Corpo da resposta (aberta com client.stream) ate `limite` bytes; passou
    -> RespostaGrande, sem ler o resto (antes uma pagina sem fim enchia a
    memoria do worker/da API). `url`: a mostrada na mensagem (padrao: a do
    pedido)."""
    limite = limite or config.RESPOSTA_MAX_BYTES
    dito = resp.headers.get("content-length", "")
    if dito.isdigit() and int(dito) > limite:
        raise RespostaGrande(_texto_grande(limite, url or resp.url))
    partes, total = [], 0
    for bloco in resp.iter_bytes():
        total += len(bloco)
        if total > limite:
            raise RespostaGrande(_texto_grande(limite, url or resp.url))
        partes.append(bloco)
    return b"".join(partes)


def texto(resp: httpx.Response, corpo: bytes) -> str:
    """Texto do corpo com a codificacao da resposta (como resp.text)."""
    return corpo.decode(resp.encoding or "utf-8", errors="replace")


def pedido(client: httpx.Client, metodo: str, url: str, limite: int | None = None,
           **extras) -> tuple[httpx.Response, bytes]:
    """Pedido com teto de bytes (le_com_teto). Devolve (resposta, corpo); erro
    HTTP sobe como httpx.HTTPStatusError. `extras`: content=, headers=..."""
    with client.stream(metodo, url, **extras) as resp:
        resp.raise_for_status()
        return resp, le_com_teto(resp, limite)


def get(client: httpx.Client, url: str, limite: int | None = None) -> tuple[httpx.Response, bytes]:
    """GET com teto de bytes — ver pedido()."""
    return pedido(client, "GET", url, limite)


# hosts que nao conectam em http:// mas respondem em https:// (ex.: saude.pa.gov.br):
# depois da primeira vez, vai direto para https e nao espera o timeout a cada pagina.
HOSTS_SO_HTTPS: set[str] = set()


def _host(url: str) -> str:
    return url.split("//", 1)[-1].split("/", 1)[0].lower()


def prefere_https(url: str) -> str:
    if url.startswith("http://") and _host(url) in HOSTS_SO_HTTPS:
        return "https://" + url[len("http://"):]
    return url


def get_com_https(client: httpx.Client, url: str) -> tuple[httpx.Response, bytes]:
    """get() que, se o http:// nao conecta, tenta o mesmo endereco em https://."""
    url = prefere_https(url)
    try:
        return get(client, url)
    except (httpx.ConnectTimeout, httpx.ConnectError):
        if not url.startswith("http://"):
            raise
        res = get(client, "https://" + url[len("http://"):])
        HOSTS_SO_HTTPS.add(_host(url))
        log.info("%s nao conectou em http — passou a usar https", _host(url))
        return res


def fetch_html(url: str, force_render: bool = False) -> str:
    """Baixa o HTML. Se force_render ou a pagina parecer SPA sem links, renderiza via Browserless."""
    if not force_render:
        with new_client() as c:
            resp, corpo = get_com_https(c, url)
            html = texto(resp, corpo)
        if config.RENDER_FALLBACK and "<a " not in html and any(m in html for m in JS_APP_MARKERS):
            log.info("Pagina parece SPA — rerenderizando via Browserless: %s", url)
            return render(url)
        return html
    return render(url)


def sem_token(texto_: str) -> str:
    """Tira o token do Chrome headless (vai na URL do servico) de um texto."""
    texto_ = re.sub(r"(?i)([?&]token=)[^&\s'\"]+", r"\1***", texto_)
    tok = config.BROWSERLESS_TOKEN
    return texto_.replace(tok, "***") if tok and len(tok) >= 4 else texto_


def _pedido_sem_token(pedido: httpx.Request) -> httpx.Request:
    return httpx.Request(pedido.method, sem_token(str(pedido.url)))


def render(url: str) -> str:
    """Consome o Browserless (headless Chrome) para renderizar a pagina. O
    destino e conferido antes (rede.checa_url), e os pedidos que a pagina faz
    dentro do Chrome para enderecos internos sao recusados
    (rejectRequestPattern). Erro do httpx sobe SEM o token do servico (antes a
    URL com ?token= ia para o log do worker e para o motivo da falha)."""
    rede.checa_url(url)
    try:
        return _render(url)
    except httpx.HTTPStatusError as e:
        pedido = _pedido_sem_token(e.request)
        raise httpx.HTTPStatusError(
            sem_token(str(e)), request=pedido, response=httpx.Response(e.response.status_code, request=pedido),
        ) from None
    except httpx.RequestError as e:
        raise type(e)(sem_token(str(e)), request=_pedido_sem_token(e.request)) from None


def _render(url: str) -> str:
    endpoint = f"{config.BROWSERLESS_URL}/content?token={config.BROWSERLESS_TOKEN}"
    corpo_pedido = {"url": url, "gotoOptions": {"waitUntil": "networkidle2"},
                    "rejectRequestPattern": rede.padroes_chrome()}
    with new_client(interno=True, timeout=config.HTTP_TIMEOUT_SECONDS * 3) as c:
        for _ in range(2):
            with c.stream("POST", endpoint, json=corpo_pedido) as resp:
                if (400 <= resp.status_code < 500 and "rejectRequestPattern" in corpo_pedido
                        and b"rejectRequestPattern" in resp.read()):
                    # versao do Browserless sem a opcao: renderiza sem o filtro
                    log.warning("Browserless nao aceita rejectRequestPattern — sem filtro de enderecos internos "
                                "dentro do Chrome (a rede propria do docker-compose continua valendo)")
                    corpo_pedido.pop("rejectRequestPattern")
                    continue
                resp.raise_for_status()
                return texto(resp, le_com_teto(resp, url=url))
    raise RuntimeError("Browserless recusou o pedido")  # nao chega aqui
