"""Arquivos do Google Drive citados no JavaScript de sites montados no navegador (SPA).

Alguns portais (ex.: caapp.com.br) nao trazem os links dos documentos no HTML:
a lista fica dentro dos arquivos .js e so aparece depois do clique. Aqui lemos
esses .js e devolvemos o link de download direto de cada arquivo do Drive,
com o nome do documento na query (vira o nome do arquivo guardado)."""
import functools
import logging
import re
import threading
import time
from urllib.parse import quote, urljoin, urlparse

from bs4 import BeautifulSoup
from celery.exceptions import SoftTimeLimitExceeded

from app import http_client

log = logging.getLogger(__name__)

MAX_SCRIPTS = 60
MAX_BYTES_JS = 3_000_000

# Pastas do Drive e .js ficam em cache so por CACHE_TTL s: com lru_cache um
# worker de vida longa nunca via um arquivo novo na pasta (nem um .js novo do
# site) ate reiniciar. Falha nao entra no cache.
CACHE_TTL = 600
_agora = time.monotonic  # os testes trocam o relogio


def _cache_ttl(maxsize: int):
    def deco(fn):
        dados: dict = {}
        trava = threading.Lock()

        @functools.wraps(fn)
        def f(chave):
            with trava:
                item = dados.get(chave)
                if item is not None and _agora() - item[0] < CACHE_TTL:
                    return item[1]
            valor = fn(chave)
            with trava:
                agora = _agora()
                if chave not in dados and len(dados) >= maxsize:
                    for k in [k for k, (t, _) in dados.items() if agora - t >= CACHE_TTL]:
                        del dados[k]
                    while len(dados) >= maxsize:  # ainda cheio: sai o mais antigo
                        del dados[min(dados, key=lambda k: dados[k][0])]
                dados[chave] = (agora, valor)
            return valor

        def cache_clear():
            with trava:
                dados.clear()

        f.cache_clear = cache_clear
        return f
    return deco

_DRIVE_ID = r"drive\.google\.com/(?:file/d/|open\?id=)([A-Za-z0-9_-]{20,})"
# {label:`Edital 01`,href:`https://drive.google.com/file/d/ID/view`}
_ROTULO = re.compile(
    r"(?:label|nome|titulo|title|name):\s*[`\"']([^`\"']{3,200})[`\"']\s*,\s*"
    r"(?:href|url|link):\s*[`\"'][^`\"']*" + _DRIVE_ID
)
_PLANILHA = re.compile(r"docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]{20,})")
_PASTA = re.compile(r"drive\.google\.com/drive/folders/([A-Za-z0-9_-]{15,})")
_ENTRADA = re.compile(r'<a href="([^"]+)"[^>]*>.*?flip-entry-title">([^<]+)<', re.S)
MAX_NIVEL_PASTA = 3
_CHUNK = re.compile(r"\./([A-Za-z0-9_.-]+\.js)")


# extensoes que o nome guardado ja pode trazer (as mesmas que
# tasks._filename_from_url reconhece; com outra, o nome viraria um hash)
_EXT_CONHECIDAS = (".pdf", ".zip", ".xlsx", ".docx", ".rar")


def url_download(file_id: str, nome: str = "") -> str:
    """Link de download direto; `nome` (rotulo do documento) vai na query e
    vira o nome do arquivo guardado. '.pdf' so e acrescentado quando o nome nao
    termina numa extensao conhecida (antes 'planilha.xlsx' virava
    'planilha.xlsx.pdf')."""
    url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    if nome:
        nome = re.sub(r"\s+", "_", nome.strip())
        nome = re.sub(r"[^\w.\-]+", "_", nome, flags=re.UNICODE).strip("_")[:120]
        if not nome.lower().endswith(_EXT_CONHECIDAS):
            nome += ".pdf"
        url += f"&nome={quote(nome)}"
    return url


def link_google(href: str, texto: str = "") -> str | None:
    """Link de arquivo do Drive ou planilha do Sheets num <a> comum -> URL de download.
    Pastas do Drive nao baixam (None)."""
    m = re.search(_DRIVE_ID, href)
    if m:
        return url_download(m.group(1), "" if texto.startswith("http") else texto)
    m = _PLANILHA.search(href)
    return url_planilha(m.group(1)) if m else None


@_cache_ttl(maxsize=256)
def _html_pasta(pasta_id: str) -> str:
    with http_client.new_client(timeout=30) as c:
        r = c.get(f"https://drive.google.com/embeddedfolderview?id={pasta_id}")
        r.raise_for_status()
        return r.text


def arquivos_da_pasta(pasta_id: str, nivel: int = 0, vistos: set | None = None) -> list[str]:
    """Links de download dos arquivos e planilhas de uma pasta PUBLICA do Drive
    (inclui subpastas, ate MAX_NIVEL_PASTA niveis). [] se a pasta nao abre."""
    vistos = vistos if vistos is not None else set()
    if pasta_id in vistos or nivel > MAX_NIVEL_PASTA:
        return []
    vistos.add(pasta_id)
    try:
        html = _html_pasta(pasta_id)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        log.warning("Pasta do Drive %s indisponivel: %s", pasta_id, exc)
        return []
    out = []
    for href, titulo in _ENTRADA.findall(html):
        sub = _PASTA.search(href)
        if sub:
            out += arquivos_da_pasta(sub.group(1), nivel + 1, vistos)
            continue
        u = link_google(href, titulo.strip())
        if u:
            out.append(u)
    return out


def links_google(href: str, texto: str = "") -> list[str]:
    """Um <a> que aponta para o Google: arquivo, planilha ou pasta -> URLs de download."""
    m = _PASTA.search(href)
    if m:
        return arquivos_da_pasta(m.group(1))
    u = link_google(href, texto)
    return [u] if u else []


def url_planilha(sheet_id: str) -> str:
    """Planilha do Google Sheets baixada como .xlsx (precisa estar publica)."""
    return (f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx"
            f"&nome=planilha_{sheet_id[:8]}.xlsx")


def links_drive_em_js(js: str) -> dict[str, str]:
    """{id_do_arquivo: rotulo ('' se nao achou)} no texto de um .js."""
    achados = {i: "" for i in re.findall(_DRIVE_ID, js)}
    for rotulo, i in _ROTULO.findall(js):
        if not achados.get(i):
            achados[i] = rotulo
    return achados


def _scripts_da_pagina(page_url: str, html: str) -> list[str]:
    host = urlparse(page_url).netloc
    soup = BeautifulSoup(html, "html.parser")
    urls = []
    for s in soup.find_all("script", src=True):
        u = urljoin(page_url, s["src"])
        if urlparse(u).netloc == host and urlparse(u).path.endswith(".js"):
            urls.append(u)
    return urls


@_cache_ttl(maxsize=64)
def _baixa_js(url: str) -> str:
    """Texto do .js, lido em streaming ate MAX_BYTES_JS bytes (antes o arquivo
    inteiro ia para a memoria e so depois era cortado)."""
    with http_client.new_client(timeout=40) as c:
        with c.stream("GET", url) as r:
            r.raise_for_status()
            partes, lidos = [], 0
            for bloco in r.iter_bytes():
                partes.append(bloco)
                lidos += len(bloco)
                if lidos >= MAX_BYTES_JS:
                    break
            corpo = b"".join(partes)[:MAX_BYTES_JS]
            return corpo.decode(r.charset_encoding or "utf-8", errors="replace")


def documentos_do_drive(page_url: str, html: str) -> list[str]:
    """Links de download dos arquivos do Drive citados nos .js da pagina e nos
    pedacos (chunks) que eles carregam. [] se a pagina nao e SPA ou nao cita Drive."""
    if "drive.google.com" in html:
        return []  # ja esta no HTML — o extrator normal pega
    scripts = _scripts_da_pagina(page_url, html)
    if not scripts:
        return []
    achados: dict[str, str] = {}
    planilhas: set[str] = set()
    vistos: set[str] = set()
    fila = list(scripts)
    while fila and len(vistos) < MAX_SCRIPTS:
        u = fila.pop(0)
        if u in vistos:
            continue
        vistos.add(u)
        try:
            js = _baixa_js(u)
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:  # um chunk fora do ar nao derruba a pagina
            log.warning("JS %s indisponivel: %s", u, exc)
            continue
        planilhas.update(_PLANILHA.findall(js))
        for i, rotulo in links_drive_em_js(js).items():
            if not achados.get(i):
                achados[i] = rotulo
        base = u.rsplit("/", 1)[0] + "/"
        fila += [base + n for n in _CHUNK.findall(js) if base + n not in vistos]
    if achados or planilhas:
        log.info("%s: %d arquivos do Drive e %d planilhas nos .js", page_url, len(achados), len(planilhas))
    return [url_download(i, r) for i, r in achados.items()] + [url_planilha(i) for i in sorted(planilhas)]
