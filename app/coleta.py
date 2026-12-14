"""Coleta generica de dados de qualquer site, configurada pelo painel (sem codigo).

Tres modos:
- ``json``: a URL devolve JSON (API) — a lista de registros e achada sozinha
  ou apontada por ``caminho`` (ex.: ``dados.itens``).
- ``tabela_html``: a pagina tem uma <table> — vira linhas/colunas (a tabela
  com mais linhas, ou a escolhida por ``caminho`` = seletor CSS).

- ``arquivos``: como ``json``, mas em vez de gerar CSV baixa os arquivos citados
  em cada registro: link do Google Drive / planilha do Google, ou, quando o
  registro nao traz link, o arquivo guardado pelo proprio portal
  (``/files/DOC-<id>``). Ver ``urls_de_arquivos``.

Paginacao: ponha ``{page}`` na URL (ex.: ``https://x/api?pagina={page}``);
a coleta anda pagina a pagina ate vir vazia/repetida ou chegar em ``max_paginas``.
"""
import hashlib
import ipaddress
import json
import re
import socket
import time
from functools import lru_cache
from typing import Iterator, Literal
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field, field_validator

from app import http_client


class ColetaConfig(BaseModel):
    url: str = Field(max_length=2000)
    modo: Literal["json", "tabela_html", "arquivos"] = "json"
    # json: caminho ate a lista ("dados.itens"; vazio = autodetecta)
    # tabela_html: seletor CSS da tabela (vazio = a tabela com mais linhas)
    caminho: str = Field(default="", max_length=255)
    max_paginas: int = Field(default=1, ge=1, le=5000)
    pagina_inicial: int = Field(default=1, ge=0, le=1_000_000)
    renderizar: bool = False  # tabela_html: carrega via Chrome headless (paginas com JS)
    cabecalhos: str = Field(default="", max_length=2000)  # "Nome: valor" por linha

    @field_validator("url")
    @classmethod
    def _url_ok(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^https?://[^\s/]+", v):
            raise ValueError("URL invalida — use http(s)://host/caminho")
        return v

    @field_validator("caminho", "cabecalhos")
    @classmethod
    def _trim(cls, v: str) -> str:
        return v.strip()


def _cabecalhos(cfg: ColetaConfig) -> dict:
    out = {}
    for linha in cfg.cabecalhos.splitlines():
        nome, sep, valor = linha.partition(":")
        if sep and nome.strip():
            out[nome.strip()] = valor.strip()
    return out


# Os cabecalhos costumam levar chave de API/senha: o painel recebe so o nome,
# com o valor trocado por MASCARA. Ao salvar/testar, uma linha que volta com a
# MASCARA recebe de novo o valor guardado (mesmo nome).
MASCARA = "********"


def oculta_cabecalhos(texto: str) -> str:
    linhas = []
    for linha in (texto or "").splitlines():
        nome, sep, valor = linha.partition(":")
        linhas.append(f"{nome.strip()}: {MASCARA}" if sep and nome.strip() and valor.strip() else linha)
    return "\n".join(linhas)


def restaura_cabecalhos(novo: str, guardado: str) -> str:
    antigos = {}
    for linha in (guardado or "").splitlines():
        nome, sep, valor = linha.partition(":")
        if sep and nome.strip():
            antigos[nome.strip().lower()] = valor.strip()
    linhas = []
    for linha in (novo or "").splitlines():
        nome, sep, valor = linha.partition(":")
        if sep and valor.strip() == MASCARA:
            antigo = antigos.get(nome.strip().lower())
            if antigo is None:
                continue  # sem valor guardado: nao manda '********' para o site
            linha = f"{nome.strip()}: {antigo}"
        linhas.append(linha)
    return "\n".join(linhas)


# ---------- extracao ----------


def _achata(obj: dict, prefixo: str = "") -> dict:
    out = {}
    for k, v in obj.items():
        chave = f"{prefixo}{k}"
        if isinstance(v, dict):
            out.update(_achata(v, chave + "."))
        elif isinstance(v, list):
            out[chave] = json.dumps(v, ensure_ascii=False)
        else:
            out[chave] = v
    return out


def _registros(lista: list) -> list[dict]:
    return [_achata(x) if isinstance(x, dict) else {"valor": x} for x in lista]


def linhas_json(data, caminho: str = "") -> list[dict]:
    if caminho:
        atual = data
        for parte in caminho.split("."):
            if isinstance(atual, dict) and parte in atual:
                atual = atual[parte]
            elif isinstance(atual, list) and parte.isdigit() and int(parte) < len(atual):
                atual = atual[int(parte)]
            else:
                raise ValueError(f"Caminho '{caminho}' nao existe na resposta (parou em '{parte}')")
        data = atual
    if isinstance(data, list):
        return _registros(data)
    if isinstance(data, dict):
        if caminho:
            return _registros([data])
        # autodetecta: primeira lista de objetos (busca em largura)
        fila = [data]
        while fila:
            d = fila.pop(0)
            for v in d.values():
                if isinstance(v, list) and v and all(isinstance(i, dict) for i in v):
                    return _registros(v)
            fila.extend(v for v in d.values() if isinstance(v, dict))
        return _registros([data])  # resposta unica: 1 registro
    raise ValueError("A resposta JSON nao e uma lista nem um objeto")


def _unicos(nomes: list[str]) -> list[str]:
    vistos: dict[str, int] = {}
    out = []
    for i, n in enumerate(nomes, 1):
        n = n or f"coluna_{i}"
        vistos[n] = vistos.get(n, 0) + 1
        out.append(n if vistos[n] == 1 else f"{n}_{vistos[n]}")
    return out


def linhas_tabela(html: str, seletor: str = "", base_url: str = "") -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    if seletor:
        achados = soup.select(seletor)
        tabelas = [e if e.name == "table" else e.find("table") for e in achados]
        tabelas = [t for t in tabelas if t is not None]
    else:
        tabelas = soup.find_all("table")
    if not tabelas:
        raise ValueError(
            f"Nenhuma tabela encontrada{f' com o seletor {seletor!r}' if seletor else ''} — "
            "se a pagina carrega os dados por JavaScript, marque 'página com JavaScript'"
        )
    tabela = max(tabelas, key=lambda t: len(t.find_all("tr")))
    cabecalho, linhas = None, []
    for tr in tabela.find_all("tr"):
        cels = tr.find_all(["th", "td"])
        textos = [re.sub(r"\s+", " ", c.get_text(" ", strip=True)) for c in cels]
        if not any(textos):
            continue
        if cabecalho is None:
            cabecalho = _unicos(textos)
            continue
        linha = dict(zip(cabecalho, textos))
        for nome, c in zip(cabecalho, cels):
            a = c.find("a", href=True)
            if a and not a["href"].lower().startswith(("javascript:", "#", "mailto:")):
                linha[f"{nome} (link)"] = urljoin(base_url, a["href"])
        linhas.append(linha)
    return linhas


# ---------- protecao: a coleta nao pode ler os servicos internos ----------
# Sem isso, "Testar" com http://minio:9000, http://rabbitmq:15672 ou
# http://host.docker.internal:5432 devolvia o conteudo dos servicos do proprio
# sistema. Redes privadas comuns (10.x, 192.168.x) continuam liberadas — podem
# ser intranet de orgao; so a rede interna do Docker e bloqueada.

_HOSTS_BLOQUEADOS = {"host.docker.internal", "gateway.docker.internal", "metadata.google.internal"}


@lru_cache(maxsize=1)
def _rede_docker():
    """Sub-rede do proprio container (/16) — onde vivem os servicos internos."""
    try:
        ip = ipaddress.ip_address(socket.gethostbyname(socket.gethostname()))
        if ip.is_private:
            return ipaddress.ip_network(f"{ip}/16", strict=False)
    except (OSError, ValueError):
        pass
    return None


def checa_destino(url: str) -> None:
    """ValueError se a URL aponta para o proprio sistema/rede interna."""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    msg = f"Endereço interno bloqueado por segurança: {host or url}"
    if not host or host in _HOSTS_BLOQUEADOS or host.endswith(".localhost"):
        raise ValueError(msg)
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is None and "." not in host:
        raise ValueError(msg)  # nomes sem dominio: localhost, minio, postgres...
    try:
        ips = {ipaddress.ip_address(i[4][0]) for i in socket.getaddrinfo(host, None)}
    except (OSError, ValueError):
        return  # nao resolve: a propria requisicao falha com erro de rede
    rede = _rede_docker()
    for ip in ips:
        if (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast
                or ip.is_reserved or (rede is not None and ip in rede)):
            raise ValueError(msg)


def _checa_requisicao(request) -> None:
    checa_destino(str(request.url))  # roda tambem a cada redirecionamento


def urls_de_arquivos(linhas, url_base: str) -> list[str]:
    """URLs de download dos arquivos citados nos registros de uma lista (modo ``arquivos``).

    - ``link`` do Google Drive ou do Google Sheets -> link de download direto,
      com o nome do documento;
    - registro SEM link e com ``id`` -> ``<site da lista>/files/DOC-<id>``
      (arquivo guardado no proprio portal; se nao existir, o download falha
      com o motivo e aparece em Falhas);
    - qualquer outro link (pagina de outro orgao, site que bloqueia robos) fica
      de fora: nao e um arquivo que este modo saiba pegar.
    Sem repeticao, na ordem em que aparecem."""
    from app import spa_js

    p = urlparse(url_base)
    origem = f"{p.scheme}://{p.netloc}"
    vistas: dict[str, str] = {}  # sem o nome na query -> url (o mesmo arquivo vem com rotulos diferentes)
    for r in linhas:
        link = str(r.get("link") or "").strip()
        if link:
            u = spa_js.link_google(link, str(r.get("nome") or "").strip())
        elif r.get("id") not in (None, ""):
            u = f"{origem}/files/DOC-{r['id']}"
        else:
            u = None
        if u:
            vistas.setdefault(u.split("&nome=")[0], u)
    return list(vistas.values())


def _pagina(cfg: ColetaConfig, url: str) -> list[dict]:
    checa_destino(url)
    if cfg.modo == "tabela_html" and cfg.renderizar:
        return linhas_tabela(http_client.render(url), cfg.caminho, url)
    with http_client.new_client(event_hooks={"request": [_checa_requisicao]}) as c:
        c.headers.update(_cabecalhos(cfg))
        resp = c.get(url)
        resp.raise_for_status()
        if cfg.modo in ("json", "arquivos"):
            return linhas_json(resp.json(), cfg.caminho)
        return linhas_tabela(resp.text, cfg.caminho, str(resp.url))


def buscar_linhas(cfg: ColetaConfig, max_paginas: int | None = None, pausa: float = 0) -> Iterator[dict]:
    paginado = "{page}" in cfg.url
    n = min(cfg.max_paginas, max_paginas or cfg.max_paginas) if paginado else 1
    anterior = None
    for i in range(n):
        linhas = _pagina(cfg, cfg.url.replace("{page}", str(cfg.pagina_inicial + i)))
        if not linhas:
            break
        assinatura = hashlib.sha1(
            json.dumps(linhas[:5], sort_keys=True, default=str).encode()
        ).hexdigest()
        if assinatura == anterior:
            break  # o site repete a ultima pagina em vez de vir vazio
        anterior = assinatura
        yield from linhas
        if paginado and i < n - 1 and pausa:
            time.sleep(pausa)


def testar(cfg: ColetaConfig, amostra: int = 15) -> dict:
    """Pre-visualizacao: busca so a 1a pagina e devolve colunas + primeiras linhas."""
    linhas = list(buscar_linhas(cfg, max_paginas=1))
    colunas: list[str] = []
    for r in linhas:
        for k in r:
            if k not in colunas:
                colunas.append(k)
    return {"colunas": colunas, "linhas": linhas[:amostra], "total_na_pagina": len(linhas)}
