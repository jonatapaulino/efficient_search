"""Coleta generica de dados de qualquer site, configurada pelo painel (sem codigo).

Cinco modos:
- ``json``: a URL devolve JSON (API) — a lista de registros e achada sozinha
  ou apontada por ``caminho`` (ex.: ``dados.itens``; ``features.*.properties``
  = o campo ``properties`` de cada item de ``features``).
- ``tabela_html``: a pagina tem uma <table> — vira linhas/colunas (a tabela
  com mais linhas, ou a escolhida por ``caminho`` = seletor CSS).
- ``planilha``: a URL devolve um arquivo de dados — CSV ou .xlsx, solto ou
  dentro de .zip/.gz — e as linhas dele viram as linhas da coleta (ver
  app/planilha.py; ``caminho`` = aba ou arquivo dentro do .zip,
  ``linha_cabecalho`` = onde estao os nomes das colunas).
- ``arquivos``: como ``json``, mas em vez de gerar CSV baixa os arquivos citados
  em cada registro: link do Google Drive / planilha do Google, ou, quando o
  registro nao traz link, o arquivo guardado pelo proprio portal
  (``/files/DOC-<id>``). Ver ``urls_de_arquivos``.
- ``arquivo``: guarda o que a URL devolve como veio (PDF, .zip, .xls, mapa...),
  sem ler por dentro.

O endereco (e o corpo do pedido) aceita marcadores:
- ``{page}``: paginacao por numero (``pagina_inicial``, ``pagina_inicial``+1...);
- ``{offset}``: paginacao por deslocamento (0, ``passo``, 2x``passo``...);
- ``{nome}``: uma variavel declarada em ``variaveis`` — a coleta faz um pedido
  por valor (por combinacao, se houver mais de uma) e o valor vira coluna;
- ``{todos-municipios-pa}`` / ``{todos-municipios-pa-6}``: os 144 codigos do
  IBGE separados por virgula, num pedido so.
A paginacao anda ate vir vazia/repetida ou chegar em ``max_paginas``.

``corpo`` preenchido = o pedido vai por POST. ``filtro`` deixa so as linhas que
interessam (ex.: ``SG_UF = PA`` num arquivo do pais inteiro).
"""
import hashlib
import itertools
import json
import logging
import re
import tempfile
import time
from typing import IO, Iterable, Iterator, Literal, NamedTuple
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

from app import config, http_client, planilha, rede
from app.municipios_pa import MUNICIPIOS_PA

log = logging.getLogger(__name__)

# pre-visualizacao ("Testar"): quanto baixa e quantas linhas le, no maximo
PREVIA_MAX_BYTES = 32 * 1024 * 1024
PREVIA_MAX_LINHAS = 30_000

_NOME_VAR = re.compile(r"^[a-z][a-z0-9_]{0,29}$")
_RESERVADOS = {"page", "offset"}
_FONTES = {
    "municipios-pa": lambda: [(str(c), n) for c, n in MUNICIPIOS_PA],
    "municipios-pa-6": lambda: [(str(c)[:6], n) for c, n in MUNICIPIOS_PA],
}
# marcadores prontos: a lista inteira num pedido so
_LISTAS = {f"todos-{k}": (lambda f=f: ",".join(c for c, _ in f())) for k, f in _FONTES.items()}


class Variavel(NamedTuple):
    nome: str
    valores: tuple  # de (valor, rotulo ou None)


def le_variaveis(texto: str) -> list[Variavel]:
    """`nome = valores`, uma por linha. Valores: `a, b, c` | `2018..2025` |
    `municipios-pa` (codigo de 7 digitos) | `municipios-pa-6` (6 digitos)."""
    out: list[Variavel] = []
    for bruta in (texto or "").splitlines():
        linha = bruta.strip()
        if not linha or linha.startswith("#"):
            continue
        nome, sep, resto = linha.partition("=")
        nome, resto = nome.strip(), resto.strip()
        if not sep or not resto:
            raise ValueError(f"Variável mal escrita: {bruta.strip()!r} — use nome = valores "
                             "(ex.: ano = 2020..2025)")
        if not _NOME_VAR.match(nome) or nome in _RESERVADOS:
            raise ValueError(f"Nome de variável inválido: {nome!r} — use letras minúsculas, números e _ "
                             "(page e offset são reservados)")
        if any(v.nome == nome for v in out):
            raise ValueError(f"A variável {nome!r} aparece duas vezes")
        if resto.lower() in _FONTES:
            valores = tuple(_FONTES[resto.lower()]())
        elif m := re.fullmatch(r"(-?\d+)\s*\.\.\s*(-?\d+)", resto):
            a, b = int(m.group(1)), int(m.group(2))
            if abs(b - a) >= 5000:
                raise ValueError(f"Intervalo grande demais em {nome!r}: {resto}")
            valores = tuple((str(n), None) for n in range(a, b + (1 if b >= a else -1), 1 if b >= a else -1))
        else:
            valores = tuple((v.strip(), None) for v in resto.split(",") if v.strip())
        if not valores:
            raise ValueError(f"A variável {nome!r} está sem valores")
        out.append(Variavel(nome, valores))
    return out


class Condicao(NamedTuple):
    coluna: str
    op: str
    valores: tuple  # ja normalizados; alternativas ("|")


_COND = re.compile(r"^(.+?)\s*(!=|!~|\^=|=|~)\s*(.*)$")


def le_filtro(texto: str) -> list[Condicao]:
    """`coluna = valor`, uma condicao por linha (todas tem de valer).
    Operadores: = (igual), != (diferente), ~ (contem), !~ (nao contem),
    ^= (comeca com). `a|b` = um ou outro. Sem diferenca de maiuscula/acento.
    Valor vazio = celula vazia (`coluna !=` deixa so as preenchidas)."""
    out = []
    for bruta in (texto or "").splitlines():
        linha = bruta.strip()
        if not linha or linha.startswith("#"):
            continue
        m = _COND.match(linha)
        if not m:
            raise ValueError(f"Filtro mal escrito: {linha!r} — use coluna = valor (ou !=, ~, !~, ^=)")
        coluna, op, valor = m.group(1).strip(), m.group(2), m.group(3)
        valores = tuple(planilha.normaliza(v) for v in valor.split("|")) or ("",)
        if op in ("~", "!~", "^=") and not all(valores):
            raise ValueError(f"Filtro {linha!r}: falta o texto depois de {op}")
        out.append(Condicao(coluna, op, valores))
    return out


class ColetaConfig(BaseModel):
    url: str = Field(max_length=4000)
    modo: Literal["json", "tabela_html", "arquivos", "planilha", "arquivo"] = "json"
    # json: caminho ate a lista ("dados.itens"; vazio = autodetecta)
    # tabela_html: seletor CSS da tabela (vazio = a tabela com mais linhas)
    # planilha: aba do .xlsx / arquivo dentro do .zip (vazio = a primeira / o maior)
    caminho: str = Field(default="", max_length=255)
    max_paginas: int = Field(default=1, ge=1, le=5000)
    pagina_inicial: int = Field(default=1, ge=0, le=1_000_000)
    renderizar: bool = False  # tabela_html: carrega via Chrome headless (paginas com JS)
    cabecalhos: str = Field(default="", max_length=2000)  # "Nome: valor" por linha
    passo: int = Field(default=0, ge=0, le=1_000_000)  # tamanho da pagina, para {offset}
    corpo: str = Field(default="", max_length=20_000)  # preenchido = POST
    variaveis: str = Field(default="", max_length=4000)  # "nome = valores" por linha
    filtro: str = Field(default="", max_length=2000)  # "coluna = valor" por linha
    linha_cabecalho: int = Field(default=1, ge=1, le=100_000)  # planilha: linha dos nomes das colunas
    # estado de uma leitura (nao faz parte da configuracao):
    # onde a lista de registros foi achada sozinha na 1a pagina (ver linhas_json)
    _achado: list = PrivateAttr(default_factory=list)
    # a pre-visualizacao leu so o comeco de um arquivo maior que o teto dela
    _cortado: bool = PrivateAttr(default=False)
    _notas: list = PrivateAttr(default_factory=list)  # o que ela leu, nesse caso

    @field_validator("url")
    @classmethod
    def _url_ok(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^https?://[^\s/]+", v):
            raise ValueError("URL invalida — use http(s)://host/caminho")
        if re.match(r"^https?://[^/?#]*[{}]", v):
            # o site e fixo: os cabecalhos guardados (chaves de API) so valem para ele
            raise ValueError("O nome do site não aceita marcadores ({...}) — use-os depois da primeira barra "
                             "do endereço")
        return v

    @field_validator("caminho", "cabecalhos", "corpo", "variaveis", "filtro")
    @classmethod
    def _trim(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def _coerente(self):
        variaveis = le_variaveis(self.variaveis)
        le_filtro(self.filtro)
        onde = self.url + "\n" + self.corpo
        for v in variaveis:
            if "{" + v.nome + "}" not in onde:
                raise ValueError(f"A variável {v.nome!r} não é usada — ponha {{{v.nome}}} no endereço "
                                 "(ou no corpo do pedido)")
        total = 1
        for v in variaveis:
            total *= len(v.valores)
        if total > config.COLETA_MAX_COMBINACOES:
            raise ValueError(f"As variáveis geram {total} pedidos, acima do limite de "
                             f"{config.COLETA_MAX_COMBINACOES} (COLETA_MAX_COMBINACOES)")
        if "{offset}" in onde and not self.passo:
            raise ValueError("Para usar {offset}, informe o tamanho da página (quantas linhas o site "
                             "devolve por pedido)")
        if self.modo == "arquivo":
            if "{page}" in onde or "{offset}" in onde:
                raise ValueError("O modo \"arquivo\" não pagina — para vários arquivos use uma variável "
                                 "(ex.: mes = 1..12)")
            if self.corpo:
                raise ValueError("O modo \"arquivo\" baixa o endereço direto: não aceita corpo de pedido (POST)")
            if self.filtro:
                raise ValueError("O modo \"arquivo\" guarda o arquivo como veio: o filtro não se aplica")
        if self.corpo and self.modo == "tabela_html" and self.renderizar:
            raise ValueError("\"Página com JavaScript\" não envia corpo de pedido (POST) — desmarque uma das duas")
        return self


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


# ---------- variaveis e marcadores ----------


def combinacoes(cfg: ColetaConfig) -> list[dict]:
    """Uma entrada por pedido a fazer: {"valores": o que entra no lugar de
    cada {nome}, "colunas": o que cada linha coletada ganha}. Sem variaveis,
    uma entrada vazia."""
    variaveis = le_variaveis(cfg.variaveis)
    out = []
    for escolha in itertools.product(*(v.valores for v in variaveis)):
        valores, colunas = {}, {}
        for v, (valor, rotulo) in zip(variaveis, escolha):
            valores[v.nome] = valor
            colunas[v.nome] = valor
            if rotulo is not None:
                colunas[f"{v.nome}_nome"] = rotulo
        out.append({"valores": valores, "colunas": colunas})
    return out


def _monta(texto: str, valores: dict) -> str:
    for nome, valor in valores.items():
        texto = texto.replace("{" + nome + "}", str(valor))
    for nome, lista in _LISTAS.items():
        if "{" + nome + "}" in texto:
            texto = texto.replace("{" + nome + "}", lista())
    return texto


def _pedido(cfg: ColetaConfig, combo: dict, indice: int = 0) -> tuple[str, str]:
    """(url, corpo) do pedido `indice` (0 = primeira pagina) de uma combinacao."""
    valores = {**combo["valores"], "page": cfg.pagina_inicial + indice, "offset": indice * cfg.passo}
    return _monta(cfg.url, valores), _monta(cfg.corpo, valores)


def primeiro_endereco(cfg: ColetaConfig) -> str:
    """O endereco do primeiro pedido (primeira combinacao, primeira pagina)."""
    return _pedido(cfg, combinacoes(cfg)[0])[0]


def enderecos(cfg: ColetaConfig) -> list[str]:
    """Modo ``arquivo``: o endereco de cada arquivo (um por combinacao)."""
    return list(dict.fromkeys(_pedido(cfg, combo)[0] for combo in combinacoes(cfg)))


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


def _anda(atual, partes: list[str], caminho: str):
    for i, parte in enumerate(partes):
        if parte == "*":
            if not isinstance(atual, list):
                raise ValueError(f"Caminho '{caminho}': o '*' pede uma lista e aqui não há uma")
            resto, saida, erro = partes[i + 1:], [], None
            for item in atual:
                try:
                    v = _anda(item, resto, caminho)
                except ValueError as exc:
                    erro = exc
                    continue
                if isinstance(v, list):
                    saida.extend(v)
                else:
                    saida.append(v)
            if atual and not saida and erro is not None:
                raise erro  # nenhum item tem o campo: o caminho esta errado
            return saida
        if isinstance(atual, dict) and parte in atual:
            atual = atual[parte]
        elif isinstance(atual, list) and parte.isdigit() and int(parte) < len(atual):
            atual = atual[int(parte)]
        else:
            raise ValueError(f"Caminho '{caminho}' nao existe na resposta (parou em '{parte}')")
    return atual


def linhas_json(data, caminho: str = "", achado: list | None = None) -> list[dict]:
    """`achado` (lista que o chamador guarda entre as paginas): onde a lista de
    registros foi achada sozinha. Nas paginas seguintes vale o mesmo lugar —
    sem isso, a pagina depois da ultima (``{"itens": []}``) era lida como "1
    registro" e entrava no resultado como uma linha de lixo."""
    if caminho:
        data = _anda(data, caminho.split("."), caminho)
    if isinstance(data, list):
        return _registros(data)
    if isinstance(data, dict):
        if caminho:
            return _registros([data])
        if achado:
            atual = data
            for chave in achado[0]:
                atual = atual.get(chave) if isinstance(atual, dict) else None
            if isinstance(atual, list):
                return _registros(atual)
        # autodetecta: primeira lista de objetos (busca em largura)
        fila = [((), data)]
        while fila:
            onde, d = fila.pop(0)
            for k, v in d.items():
                if isinstance(v, list) and v and all(isinstance(i, dict) for i in v):
                    if achado is not None:
                        achado[:] = [onde + (k,)]
                    return _registros(v)
            fila.extend((onde + (k,), v) for k, v in d.items() if isinstance(v, dict))
        return _registros([data])  # resposta unica: 1 registro
    if data is None and caminho:
        return []  # o campo existe e veio nulo: sem registros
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


# ---------- filtro ----------


def _texto(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return planilha.normaliza(v)


def _vale(cond: Condicao, valor: str) -> bool:
    if cond.op == "=":
        return valor in cond.valores
    if cond.op == "!=":
        return valor not in cond.valores
    if cond.op == "~":
        return any(a in valor for a in cond.valores)
    if cond.op == "!~":
        return not any(a in valor for a in cond.valores)
    return valor.startswith(cond.valores)  # ^=


class _Filtro:
    """Aplica as condicoes; os nomes de coluna do filtro sao casados com os
    dos dados (sem diferenca de maiuscula/acento) nas primeiras linhas — uma
    coluna que nao existe e erro, nao "nenhuma linha"."""

    def __init__(self, texto: str):
        self.condicoes = le_filtro(texto)
        self._chaves: list[str] | None = None

    def _resolve(self, amostra: list[dict]) -> None:
        colunas: dict[str, None] = {}
        for r in amostra:
            colunas.update(dict.fromkeys(r))
        por_norma: dict[str, list[str]] = {}
        for c in colunas:
            por_norma.setdefault(planilha.normaliza(c), []).append(c)
        chaves = []
        for cond in self.condicoes:
            if cond.coluna in colunas:
                chaves.append(cond.coluna)
                continue
            parecidas = por_norma.get(planilha.normaliza(cond.coluna), [])
            if len(parecidas) != 1:
                lista = ", ".join(list(colunas)[:40]) + ("…" if len(colunas) > 40 else "")
                raise ValueError(f"O filtro usa a coluna {cond.coluna!r}, que não existe nos dados — "
                                 f"colunas: {lista}")
            chaves.append(parecidas[0])
        self._chaves = chaves

    def aplica(self, linhas: Iterable[dict]) -> Iterator[dict]:
        if not self.condicoes:
            yield from linhas
            return
        it = iter(linhas)
        if self._chaves is None:
            amostra = list(itertools.islice(it, 200))
            if not amostra:
                return
            self._resolve(amostra)
            it = itertools.chain(amostra, it)
        pares = list(zip(self.condicoes, self._chaves))
        for r in it:
            if all(_vale(cond, _texto(r.get(chave))) for cond, chave in pares):
                yield r


# ---------- protecao: a coleta nao pode ler os servicos internos ----------
# Sem isso, "Testar" com http://minio:9000, http://rabbitmq:15672 ou
# http://host.docker.internal:5432 devolvia o conteudo dos servicos do proprio
# sistema. A regra (e a conexao no IP conferido) fica em app/rede.py e vale
# para todo pedido da coleta, inclusive redirecionamentos.


def checa_destino(url: str) -> None:
    """ValueError (rede.DestinoBloqueado) se a URL aponta para o proprio
    sistema/rede interna — conferencia antecipada, com mensagem clara na tela."""
    rede.checa_url(url)


def _so_no_host_da_fonte(url: str, nomes: set):
    """Gancho de pedido: os cabecalhos da fonte (chaves de API, tokens) so vao
    para o host da propria fonte — num redirecionamento para outro host saem do
    pedido (o httpx so tira o Authorization; um X-Api-Key ia junto)."""
    origem = httpx.URL(url).host

    def gancho(request: httpx.Request) -> None:
        if request.url.host != origem:
            for nome in nomes:
                request.headers.pop(nome, None)
    return gancho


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


# ---------- pedidos ----------


def cliente(cfg: ColetaConfig, url: str) -> httpx.Client:
    """Cliente HTTP com os cabecalhos da fonte (que so vao para o site dela)."""
    cabecalhos = _cabecalhos(cfg)
    c = http_client.new_client(event_hooks={"request": [_so_no_host_da_fonte(url, set(cabecalhos))]})
    c.headers.update(cabecalhos)
    return c


def _envio(cfg: ColetaConfig, corpo: str) -> tuple[str, dict]:
    """(metodo, extras do pedido). Corpo que comeca com { ou [ vai como JSON;
    o resto, como formulario — salvo se os cabecalhos da fonte disserem outro."""
    if not corpo:
        return "GET", {}
    extras: dict = {"content": corpo.encode("utf-8")}
    if not any(n.lower() == "content-type" for n in _cabecalhos(cfg)):
        tipo = "application/json" if corpo.lstrip()[:1] in ("{", "[") else "application/x-www-form-urlencoded"
        extras["headers"] = {"Content-Type": tipo}
    return "POST", extras


def _uma_vez_mais(fn):
    """Repete uma vez se a conexao nem chegou a abrir (ha site que derruba
    uma conexao a cada tantas): nada foi enviado, entao repetir e seguro."""
    try:
        return fn()
    except httpx.ConnectError:
        time.sleep(1)
        return fn()


def _baixa(cfg: ColetaConfig, url: str, corpo: str, limite: int, corta: bool) -> tuple[IO[bytes], bool]:
    """Baixa a resposta para um arquivo temporario em disco. Devolve (arquivo,
    cortado). Acima de `limite`: `corta` = guarda so o comeco (pre-visualizacao);
    senao ValueError."""
    metodo, extras = _envio(cfg, corpo)
    tmp = tempfile.TemporaryFile()
    try:
        with cliente(cfg, url) as c, c.stream(metodo, url, **extras) as resp:
            resp.raise_for_status()
            total, cortado = 0, False
            for bloco in resp.iter_bytes(256 * 1024):
                if total + len(bloco) > limite:
                    if not corta:
                        raise ValueError(f"o arquivo de {url} passa de {limite // (1024 * 1024)} MB "
                                         "(ARQUIVO_MAX_BYTES)")
                    tmp.write(bloco[: limite - total])
                    cortado = True
                    break
                tmp.write(bloco)
                total += len(bloco)
        tmp.seek(0)
        return tmp, cortado
    except BaseException:
        tmp.close()
        raise


def _linhas_do_arquivo(cfg: ColetaConfig, url: str, corpo: str, previa: bool) -> Iterator[dict]:
    limite = PREVIA_MAX_BYTES if previa else config.ARQUIVO_MAX_BYTES

    def baixa():
        return _baixa(cfg, url, corpo, limite, corta=previa)

    tmp, cortado = _uma_vez_mais(baixa)
    cfg._cortado = cfg._cortado or cortado
    try:
        yield from planilha.linhas(tmp, cfg.caminho, cfg.linha_cabecalho, incompleto=cortado, notas=cfg._notas)
    finally:
        tmp.close()


def _pagina(cfg: ColetaConfig, url: str, corpo: str = "", previa: bool = False) -> Iterable[dict]:
    checa_destino(url)
    if cfg.modo == "tabela_html" and cfg.renderizar:
        return linhas_tabela(http_client.render(url), cfg.caminho, url)
    if cfg.modo == "planilha":
        return _linhas_do_arquivo(cfg, url, corpo, previa)
    metodo, extras = _envio(cfg, corpo)

    def busca():
        with cliente(cfg, url) as c:
            if metodo == "GET":
                return http_client.get(c, url)  # com teto de bytes (RESPOSTA_MAX_BYTES)
            return http_client.pedido(c, metodo, url, **extras)

    resp, dados = _uma_vez_mais(busca)
    if cfg.modo in ("json", "arquivos"):
        if resp.status_code == 204 or not dados.strip():
            return []  # "sem conteudo": pagina vazia
        return linhas_json(json.loads(dados), cfg.caminho, cfg._achado)
    return linhas_tabela(http_client.texto(resp, dados), cfg.caminho, str(resp.url))


class _SemDados(Exception):
    """A primeira pagina de uma combinacao respondeu HTTP 404."""

    def __init__(self, erro: httpx.HTTPStatusError):
        super().__init__(str(erro))
        self.erro = erro


def _avisa(avisos: list[str] | None, url: str, aviso: str) -> None:
    log.warning("Coleta %s: %s", url, aviso)
    if avisos is not None and aviso not in avisos:
        avisos.append(aviso)


def _linhas_da_combinacao(cfg: ColetaConfig, combo: dict, n: int, pausa: float,
                          avisos: list[str] | None, previa: bool) -> Iterator[dict]:
    onde = cfg.url + "\n" + cfg.corpo
    por_offset = "{offset}" in onde
    paginado = por_offset or "{page}" in onde
    n = n if paginado else 1
    anterior, curta = None, 0
    for i in range(n):
        url, corpo = _pedido(cfg, combo, i)
        try:
            # (cfg, url) quando nao ha mais nada a dizer: e a forma antiga da chamada
            if previa:
                linhas = _pagina(cfg, url, corpo, True)
            else:
                linhas = _pagina(cfg, url, corpo) if corpo else _pagina(cfg, url)
            it = iter(linhas)
            cabeca = list(itertools.islice(it, 5))  # no modo planilha o download acontece aqui
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            if i == 0:
                raise _SemDados(exc) from exc
            break  # ha API que responde 404 depois da ultima pagina
        if not cabeca:
            break
        assinatura = hashlib.sha1(
            json.dumps(cabeca, sort_keys=True, default=str).encode()
        ).hexdigest()
        if assinatura == anterior:
            break  # o site repete a ultima pagina em vez de vir vazio
        if curta:
            raise ValueError(f"O site devolveu {curta} linhas num pedido, menos que o tamanho da página "
                             f"informado ({cfg.passo}), e ainda havia dados depois — ficariam linhas de fora. "
                             f"Diminua o tamanho da página para {curta}")
        anterior = assinatura
        lidas = 0
        for linha in itertools.chain(cabeca, it):
            lidas += 1
            yield linha
        if por_offset:
            if lidas < cfg.passo:
                curta = lidas
            elif lidas > cfg.passo:
                _avisa(avisos, cfg.url, f"o site devolveu {lidas} linhas num pedido, mais que o tamanho da página "
                                        f"informado ({cfg.passo}) — pode haver linhas repetidas; confira o endereço")
        if paginado and i < n - 1 and pausa:
            time.sleep(pausa)
    else:
        # a previa le uma pagina so, de proposito; pagina menor que o tamanho = acabou
        if paginado and not previa and not curta:
            _avisa(avisos, cfg.url, f"parou no limite de {n} página(s) com a última cheia — o site pode ter mais; "
                                    "aumente \"páginas\" na fonte")


def _linhas(cfg: ColetaConfig, max_paginas: int | None, pausa: float, avisos: list[str] | None,
            previa: bool = False) -> Iterator[dict]:
    combos = combinacoes(cfg)
    if previa:
        combos = combos[:1]
    n = min(cfg.max_paginas, max_paginas or cfg.max_paginas)
    filtro = _Filtro(cfg.filtro)
    sem_dados: list[httpx.HTTPStatusError] = []
    for k, combo in enumerate(combos):
        colunas = combo["colunas"]
        brutas = _linhas_da_combinacao(cfg, combo, n, pausa, avisos, previa)
        if colunas:
            brutas = ({**colunas, **linha} for linha in brutas)
        try:
            yield from filtro.aplica(brutas)
        except _SemDados as exc:
            if len(combos) == 1:
                raise exc.erro from None
            sem_dados.append(exc.erro)
        if pausa and k < len(combos) - 1:
            time.sleep(pausa)
    if sem_dados and len(sem_dados) == len(combos):
        raise sem_dados[0]  # nenhuma combinacao existe no site: o endereco esta errado
    if sem_dados:
        _avisa(avisos, cfg.url, f"{len(sem_dados)} de {len(combos)} combinações das variáveis não têm dados "
                                "no site (HTTP 404) e ficaram de fora")


def buscar_linhas(cfg: ColetaConfig, max_paginas: int | None = None, pausa: float = 0,
                  avisos: list[str] | None = None) -> Iterator[dict]:
    """avisos: recebe o que a coleta deixou de fora sem falhar — parou no
    limite de paginas com a ultima cheia (o site pode ter mais), combinacoes
    de variaveis sem dados no site."""
    return _linhas(cfg, max_paginas, pausa, avisos)


def _colunas(linhas: list[dict]) -> list[str]:
    colunas: dict[str, None] = {}
    for r in linhas:
        colunas.update(dict.fromkeys(r))
    return list(colunas)


def _testa_arquivo(cfg: ColetaConfig) -> dict:
    """Modo ``arquivo``: lista os enderecos e confere o primeiro (tipo/tamanho)."""
    urls = enderecos(cfg)
    url = urls[0]
    checa_destino(url)

    def espia():
        with cliente(cfg, url) as c, c.stream("GET", url) as resp:
            resp.raise_for_status()
            inicio = b""
            for bloco in resp.iter_bytes(4096):
                inicio += bloco
                if len(inicio) >= 2048:
                    break
            return resp.headers.get("content-type", ""), resp.headers.get("content-length", ""), inicio

    tipo, tamanho, inicio = _uma_vez_mais(espia)
    if parece_pagina(inicio, tipo):
        raise ValueError("O endereço devolve uma página (HTML), não um arquivo — confira se o link é o do "
                         "arquivo, e não o da página que o lista")
    linhas = [{"endereço": u, "tipo": "", "tamanho": ""} for u in urls[:15]]
    linhas[0]["tipo"] = tipo.split(";")[0].strip() or "não informado"
    linhas[0]["tamanho"] = f"{int(tamanho) / (1024 * 1024):.1f} MB" if tamanho.isdigit() else "não informado"
    return {"colunas": ["endereço", "tipo", "tamanho"], "linhas": linhas, "total_na_pagina": len(urls),
            "combinacoes": len(urls), "parcial": False, "avisos": []}


def parece_pagina(inicio: bytes, tipo: str = "") -> bool:
    """Pagina HTML no lugar do arquivo (erro com HTTP 200, tela de login...)."""
    cabeca = inicio.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if cabeca.startswith((b"<!doctype html", b"<html", b"<head", b"<body")) or b"<html" in cabeca[:1024]:
        return True
    return (tipo or "").split(";")[0].strip().lower() in ("text/html", "application/xhtml+xml")


def testar(cfg: ColetaConfig, amostra: int = 15) -> dict:
    """Pre-visualizacao: busca so a 1a pagina da 1a combinacao e devolve colunas
    + primeiras linhas. `parcial`: a leitura parou antes do fim (arquivo grande)
    — o total e so do trecho lido."""
    if cfg.modo == "arquivo":
        return _testa_arquivo(cfg)
    avisos: list[str] = []
    linhas, parcial = [], False
    cfg._cortado = False
    cfg._notas.clear()
    for linha in _linhas(cfg, 1, 0, avisos, previa=True):
        linhas.append(linha)
        if len(linhas) >= PREVIA_MAX_LINHAS:
            parcial = True
            break
    avisos.extend(n for n in cfg._notas if n not in avisos)
    return {"colunas": _colunas(linhas), "linhas": linhas[:amostra], "total_na_pagina": len(linhas),
            "combinacoes": len(combinacoes(cfg)), "parcial": parcial or cfg._cortado, "avisos": avisos}
