"""Pecas comuns aos coletores (dados abertos do Executivo, ALEPA, TJPA, TCM, MPPA,
DPE, SIGPLAN): pedido HTTP com novas tentativas, leitura de JSON/listas,
paginacao, numeros e datas no formato brasileiro, meses e nomes de coluna.

Regra central: erro ou resposta fora do formato NUNCA vira "zero linhas", "fim
da paginacao" ou "sem dados". Zero linhas so vale quando a fonte diz que nao ha
nada: HTTP 204, lista vazia dentro de um envelope correto, ou o aviso de
"nenhum registro" do proprio site. O resto sobe como ErroTransitorio (falha
passageira) ou RespostaInvalida (a fonte respondeu fora do formato) — as
tarefas tentam de novo e, esgotadas as tentativas, a unidade fica FAILED."""

import logging
import re
import time
import unicodedata
from datetime import datetime
from typing import Callable, Iterator, Optional

import httpx

from app.erros import ErroTransitorio, RespostaInvalida

log = logging.getLogger(__name__)

# espera entre tentativas — os testes trocam por uma funcao que nao dorme
_dormir = time.sleep


def pausa(segundos: float) -> None:
    if segundos and segundos > 0:
        _dormir(segundos)


# ------------------------------------------------------------------- textos
def sem_acento(texto) -> str:
    return unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode()


def slug(texto, padrao: str = "") -> str:
    """Nome de coluna: 'Remuneração Bruta (R$)' -> 'remuneracao_bruta_r'."""
    return re.sub(r"[^a-z0-9]+", "_", sem_acento(texto).lower()).strip("_") or padrao


def texto_html(h: str) -> str:
    """Texto visivel de um trecho de HTML (sem tags, entidades decodificadas)."""
    import html

    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()


_SEM_DADOS = re.compile(
    r"nenhum[a]?\s+(registro|resultado|dado|informac|servidor|lancamento|item|documento)"
    r"|nao\s+(ha|existe[m]?|foram\s+encontrad\w*|foi\s+encontrad\w*|constam?)\s+"
    r"(registro|dado|resultado|informac|servidor|lancamento|item|documento)"
    r"|(registro|dado|resultado)s?\s+nao\s+encontrad"
    r"|sem\s+(dados|registros|resultados|informacoes)"
    r"|nada\s+(foi\s+)?encontrado"
)


def aviso_sem_dados(texto: str) -> bool:
    """True se o texto da pagina traz o aviso do proprio site de que nao ha
    registros ('Nenhum registro encontrado', 'Não há dados', 'Sem dados'...).
    Pagina de erro ('nao foi possivel', 'erro interno') nao conta."""
    return bool(_SEM_DADOS.search(sem_acento(texto).lower()))


# ------------------------------------------------------------------ numeros
_GRUPOS = {".": re.compile(r"\d{1,3}(\.\d{3})*"), ",": re.compile(r"\d{1,3}(,\d{3})*")}


def numero(texto, decimal: Optional[str] = None) -> Optional[float]:
    """Numero escrito como nos portais -> float; None se nao e numero.

    decimal=',' (formato brasileiro estrito): '.' e milhar e ',' e decimal —
      'R$ 1.234,56' -> 1234.56, '1.641' -> 1641.0.
    decimal=None (detecta, para portais que alternam o formato): com '.' e ','
      juntos, o ULTIMO e o decimal ('9,328.00' e '1.641,70'); com um so tipo de
      separador, grupos exatos de 3 digitos sao milhar ('1.641' -> 1641,
      '1.234.567' -> 1234567) e o resto e decimal ('1641,7', '12.5', '0.641').
    Aceita 'R$', espacos, sinal e o negativo contabil '(1.234,56)'."""
    if isinstance(texto, bool) or texto is None:
        return None
    if isinstance(texto, (int, float)):
        return float(texto)
    s = re.sub(r"\s+", "", str(texto).replace("R$", "").replace(" ", ""))
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    if s[:1] in "+-" and s:
        neg, s = (s[0] == "-") != neg, s[1:]
    if not s or not re.fullmatch(r"[\d.,]+", s) or not re.search(r"\d", s):
        return None
    if decimal == ",":
        s = s.replace(".", "").replace(",", ".")
    elif decimal == ".":
        s = s.replace(",", "")
    else:
        p, v = s.rfind("."), s.rfind(",")
        if p >= 0 and v >= 0:
            dec = "." if p > v else ","
            mil = "," if dec == "." else "."
            inteiro, _, frac = s.rpartition(dec)
            if dec in inteiro or not frac.isdigit() or not _GRUPOS[mil].fullmatch(inteiro):
                return None
            s = inteiro.replace(mil, "") + "." + frac
        elif p >= 0 or v >= 0:
            sep = "." if p >= 0 else ","
            partes = s.split(sep)
            if len(partes) > 2:  # '1.234.567': so pode ser milhar
                if not _GRUPOS[sep].fullmatch(s):
                    return None
                s = s.replace(sep, "")
            else:
                esq, dir_ = partes
                if not dir_.isdigit():
                    return None
                milhar = len(dir_) == 3 and 1 <= len(esq) <= 3 and esq.isdigit() and not esq.startswith("0")
                s = esq + dir_ if milhar else (esq or "0") + "." + dir_
    try:
        valor = float(s)
    except ValueError:
        return None
    return -valor if neg else valor


# -------------------------------------------------------------------- datas
_RE_DATA_BR = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?")
_RE_DATA_ISO = re.compile(
    r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?")


def ano_mes(valor, contexto: str = "data") -> Optional[tuple[int, int]]:
    """'31/01/2025', '2025-01-31' ou '2025-01-31T00:00:00' -> (2025, 1).
    Vazio/None -> None (a linha nao traz a data). Qualquer outro formato ->
    RespostaInvalida: antes a linha era descartada em silencio e uma mudanca de
    formato na API zerava o periodo inteiro."""
    if valor is None or (isinstance(valor, str) and not valor.strip()):
        return None
    s = str(valor).strip()
    m = _RE_DATA_BR.fullmatch(s)
    if m:
        ano, mes = int(m.group(3)), int(m.group(2))
    else:
        m = _RE_DATA_ISO.fullmatch(s)
        if not m:
            raise RespostaInvalida(f"{contexto}: data em formato desconhecido ({s[:40]!r})")
        ano, mes = int(m.group(1)), int(m.group(2))
    if not (1 <= mes <= 12 and 1900 <= ano <= 2100):
        raise RespostaInvalida(f"{contexto}: data invalida ({s[:40]!r})")
    return ano, mes


def meses(inicio: tuple[int, int], ate: Optional[tuple[int, int]] = None, com_13: bool = False) -> list[dict]:
    """[{'ano','mes'}] de `inicio` ate `ate` (padrao: o mes corrente), crescente.
    com_13: inclui o mes 13 (13o salario) de cada ano logo depois de dezembro —
    o 13 conta como dezembro na comparacao com o intervalo."""
    hoje = datetime.now()
    ate = ate or (hoje.year, hoje.month)
    return [
        {"ano": a, "mes": m}
        for a in range(inicio[0], ate[0] + 1)
        for m in range(1, 14 if com_13 else 13)
        if inicio <= (a, min(m, 12)) <= ate
    ]


def chave_mes(ano: int, mes: int) -> tuple[int, int]:
    """(ano, mes) para comparar com um intervalo: o mes 13 (13o salario) conta
    como dezembro — antes (2025, 13) ficava fora de jan..dez/2025."""
    return int(ano), min(int(mes), 12)


# ------------------------------------------------------------- pedido HTTP
def _retentavel(status: int) -> bool:
    """5xx, 429 (muitos pedidos) e 408 (o servidor cansou de esperar)."""
    return status >= 500 or status in (408, 429)


def _espera(tentativa: int, base: float, resp: Optional[httpx.Response]) -> float:
    if resp is not None and resp.status_code == 429:
        ra = resp.headers.get("retry-after", "")
        if ra.isdigit():
            return min(float(ra), 60.0)
    return min(base * (2 ** tentativa), 60.0)


def _descricao(exc: Optional[BaseException]) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if exc is None:
        return "sem resposta"
    return f"{type(exc).__name__}: {exc}"[:200]


def requisicao(client: httpx.Client, metodo: str, url: str, *, tentativas: int = 3, espera: float = 2.0,
               contexto: Optional[str] = None, **kw) -> httpx.Response:
    """Pedido HTTP que so devolve resposta 2xx (204 incluso).

    - 5xx, 429, 408 e erro de conexao/tempo: tenta de novo com espera crescente;
      esgotadas as tentativas -> ErroTransitorio (com o ultimo erro encadeado);
    - outro 4xx: httpx.HTTPStatusError na hora, sem nova tentativa (pedido errado
      nao melhora repetindo)."""
    ultimo: Optional[BaseException] = None
    for i in range(max(1, tentativas)):
        resp = None
        try:
            resp = client.request(metodo, url, **kw)
        except httpx.TransportError as e:  # conexao recusada/caiu, tempo esgotado
            ultimo = e
        else:
            if resp.is_success:
                return resp
            if not _retentavel(resp.status_code):
                resp.raise_for_status()  # 4xx (ou 1xx/3xx inesperado): sem nova tentativa
            ultimo = httpx.HTTPStatusError(
                f"HTTP {resp.status_code} em {resp.request.url}", request=resp.request, response=resp)
        if i < tentativas - 1:
            pausa(_espera(i, espera, resp))
    raise ErroTransitorio(
        f"{contexto or url}: {_descricao(ultimo)} (apos {max(1, tentativas)} tentativas)") from ultimo


def tentar(fn: Callable, *, tentativas: int = 3, espera: float = 5.0, contexto: str = ""):
    """Roda fn() de novo quando a falha e passageira (ErroTransitorio, rede,
    5xx/429/408); outro erro sobe na hora. Esgotou: sobe o ultimo
    ErroTransitorio, ou um ErroTransitorio no lugar do erro de rede."""
    ultimo: Optional[BaseException] = None
    for i in range(max(1, tentativas)):
        try:
            return fn()
        except httpx.HTTPStatusError as e:
            if not _retentavel(e.response.status_code):
                raise
            ultimo = e
        except (ErroTransitorio, httpx.TransportError, TimeoutError, ConnectionError) as e:
            ultimo = e
        if i < tentativas - 1:
            log.warning("%s: %s; tentando de novo", contexto or "coleta", _descricao(ultimo))
            pausa(espera * (i + 1))
    if isinstance(ultimo, ErroTransitorio):
        raise ultimo
    raise ErroTransitorio(f"{contexto}: {_descricao(ultimo)} (apos {max(1, tentativas)} tentativas)") from ultimo


# --------------------------------------------------------------------- JSON
def _amostra(resp: httpx.Response) -> str:
    return re.sub(r"\s+", " ", resp.text[:120]).strip()


def json_de(resp: httpx.Response, contexto: str = ""):
    """Corpo JSON da resposta. Corpo vazio ou que nao e JSON (pagina HTML de
    erro com HTTP 200, por exemplo) -> RespostaInvalida."""
    if not resp.content.strip():
        raise RespostaInvalida(f"{contexto}: resposta vazia (HTTP {resp.status_code}) onde se esperava JSON")
    try:
        return resp.json()
    except ValueError as e:
        raise RespostaInvalida(f"{contexto}: resposta nao e JSON (HTTP {resp.status_code}: {_amostra(resp)!r})") from e


def _resumo_corpo(corpo) -> str:
    if isinstance(corpo, dict):
        msg = corpo.get("message") or corpo.get("mensagem") or corpo.get("error") or corpo.get("erro")
        txt = f"chaves {sorted(corpo)[:8]}"
        return f"{txt}, mensagem {str(msg)[:120]!r}" if msg else txt
    return type(corpo).__name__


def lista_json(corpo, chave: str = "data", contexto: str = "") -> list:
    """Lista de registros de um JSON: lista plana ou {chave: [...]}. Envelope
    sem a lista (ex.: {'status': 500, 'error': ...} com HTTP 200) ->
    RespostaInvalida — antes virava [] e o periodo ficava 'sem dados'."""
    if isinstance(corpo, list):
        return corpo
    if isinstance(corpo, dict) and isinstance(corpo.get(chave), list):
        return corpo[chave]
    raise RespostaInvalida(f"{contexto}: JSON sem a lista '{chave}' ({_resumo_corpo(corpo)})")


_CHAVES_TOTAL = ("qtd_registros", "qtdRegistros", "totalRegistros", "totalElements", "total_registros")


def total_json(corpo) -> Optional[int]:
    """Total de registros informado pela API (quando ela informa)."""
    if not isinstance(corpo, dict):
        return None
    for k in _CHAVES_TOTAL:
        v = corpo.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, int) or (isinstance(v, str) and v.isdigit()):
            return int(v)
    return None


MAX_PAGINAS = 20000


def paginar_json(client: httpx.Client, url: str, params: Optional[dict] = None, *, tamanho: int,
                 chave_pagina: str = "pagina", chave_tamanho: str = "quantidade", chave: str = "data",
                 pausa_paginas: float = 0, exige_linhas: bool = False, contexto: Optional[str] = None,
                 tentativas: int = 3) -> Iterator[dict]:
    """Percorre uma API paginada (pagina 1, 2, ... + tamanho) sem perder pagina.

    - Com total informado (qtd_registros, totalRegistros...): segue ate ele;
      pagina vazia (ou repetida) antes disso = RespostaInvalida (truncada).
    - Sem total: pagina CURTA nao encerra — o servidor pode limitar o tamanho
      abaixo do pedido; pede a seguinte e so para na pagina vazia.
    - API que ignora 'pagina' e devolve sempre o mesmo bloco: para quando ele
      repete; se esse bloco veio com exatamente o tamanho pedido (limite do
      servidor, com mais linhas que nao ha como pedir) = RespostaInvalida.
    - exige_linhas: lista vazia ja na 1a pagina = RespostaInvalida (fontes que
      sempre tem registros e que respondem vazio quando o pedido nao serve)."""
    ctx = contexto or url
    pagina, recebidas, total, primeira, tam1, anterior = 1, 0, None, None, 0, None
    while True:
        if pagina > MAX_PAGINAS:
            raise RespostaInvalida(f"{ctx}: paginacao passou de {MAX_PAGINAS} paginas sem terminar")
        resp = requisicao(client, "GET", url, params={**(params or {}), chave_pagina: pagina, chave_tamanho: tamanho},
                          tentativas=tentativas, contexto=f"{ctx} (pagina {pagina})")
        corpo = [] if resp.status_code == 204 else json_de(resp, f"{ctx} (pagina {pagina})")
        linhas = lista_json(corpo, chave, f"{ctx} (pagina {pagina})")
        if total is None:
            total = total_json(corpo)
        de_total = f" de {total}" if total is not None else ""
        if pagina > 1 and linhas and linhas[0] == primeira:
            if tam1 == tamanho or (total is not None and recebidas < total):
                raise RespostaInvalida(
                    f"{ctx}: a pagina {pagina} repetiu a 1a ({recebidas}{de_total} registros lidos); a API "
                    f"parece limitar a resposta a {tam1} linhas e nao pagina o resto")
            return
        if linhas and anterior is not None and linhas[0] == anterior:
            # API que devolve a ULTIMA pagina de novo quando se pede alem do fim:
            # ja foi lida — e o fim (sem isso, pagina curta que nao encerra
            # rodaria ate MAX_PAGINAS)
            if total is not None and recebidas < total:
                raise RespostaInvalida(
                    f"{ctx}: a pagina {pagina} repetiu a anterior com {recebidas}{de_total} registros lidos")
            return
        if not linhas:
            if total is not None and recebidas < total:
                raise RespostaInvalida(
                    f"{ctx}: pagina {pagina} veio vazia com {recebidas}{de_total} registros (resposta truncada)")
            if pagina == 1 and exige_linhas:
                raise RespostaInvalida(f"{ctx}: lista vazia (esta fonte sempre tem registros)")
            return
        if pagina == 1:
            primeira, tam1 = linhas[0], len(linhas)
        anterior = linhas[0]
        yield from linhas
        recebidas += len(linhas)
        if total is not None and recebidas >= total:
            return
        pagina += 1
        pausa(pausa_paginas)
