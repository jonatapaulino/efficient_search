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

from app.erros import ErroTransitorio, PaginaDeErro, RespostaInvalida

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

    h = _RE_SCRIPT.sub(" ", h or "")
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h))).strip()


# conteudo de <script>/<style> nao e texto da pagina: o "Nenhum registro
# encontrado" da traducao do DataTables apareceria em qualquer pagina de erro
_RE_SCRIPT = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)


_OBJ_SEM_DADOS = (r"(registro|dado|resultado|informac|servidor|lancamento|item|documento|despesa|receita"
                  r"|ocorrencia|contrato|licitac|empenho|pagamento)")
_SEM_DADOS = re.compile(
    rf"nenhum[a]?\s+{_OBJ_SEM_DADOS}"
    r"|nao\s+(ha|existe[m]?|foram\s+(encontrad|localizad)\w*|foi\s+(encontrad|localizad)\w*|constam?)\s+"
    rf"{_OBJ_SEM_DADOS}"
    r"|(registro|dado|resultado)s?\s+nao\s+(encontrad|localizad)"
    r"|nao\s+retornou\s+(nenhum\w*\s+)?(registro|resultado|dado)"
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


class ContaDatas:
    """(ano, mes) do campo de data de cada linha de uma leitura, contando as
    linhas sem data e as com data invalida. Uma data absurda ('00/00/0000',
    '31/12/9999', 'A definir') deixa SO aquela linha fora de qualquer periodo,
    com aviso no log — derrubar a leitura faria todos os meses e orgaos do ano
    falharem, e de novo em toda coleta. Mudanca de formato da API aparece em
    confere(): nenhuma linha com data valida, ou mais da metade com data em
    formato desconhecido -> RespostaInvalida. estrito=False: so avisa (listas
    pequenas, em que uma linha estranha ja seria 'a maioria')."""

    def __init__(self, rotulo: str, campo: str, *, estrito: bool = True):
        self.rotulo, self.campo, self.estrito = rotulo, campo, estrito
        self.lidas = self.sem_data = self.invalidas = 0
        self.exemplos: list[str] = []

    def mes(self, linha) -> Optional[tuple[int, int]]:
        """(ano, mes) da linha; None = fora de qualquer periodo (sem data ou invalida)."""
        self.lidas += 1
        valor = linha.get(self.campo) if isinstance(linha, dict) else None
        try:
            ym = ano_mes(valor, f"campo {self.campo}")
        except RespostaInvalida:
            self.invalidas += 1
            if len(self.exemplos) < 3:
                self.exemplos.append(repr(str(valor)[:40]))
            return None
        if ym is None:
            self.sem_data += 1
        return ym

    def confere(self) -> None:
        """Chamar no fim da leitura (ver a docstring da classe)."""
        if not self.lidas or not (self.sem_data or self.invalidas):
            return
        ex = f" (ex.: {', '.join(self.exemplos)})" if self.exemplos else ""
        if self.estrito:
            if self.sem_data + self.invalidas == self.lidas:
                raise RespostaInvalida(
                    f"{self.rotulo}: nenhuma das {self.lidas} linhas traz '{self.campo}' com data valida "
                    f"({self.sem_data} sem data, {self.invalidas} em formato desconhecido{ex})")
            if self.invalidas * 2 > self.lidas:
                raise RespostaInvalida(
                    f"{self.rotulo}: {self.invalidas} de {self.lidas} linhas com '{self.campo}' em formato "
                    f"desconhecido{ex} — o formato da API mudou?")
        log.warning("%s: %d de %d linhas fora de qualquer periodo (%d sem '%s', %d com data invalida%s)",
                    self.rotulo, self.sem_data + self.invalidas, self.lidas, self.sem_data, self.campo,
                    self.invalidas, ex)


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
    5xx/429/408, PaginaDeErro); outro erro sobe na hora — inclusive a
    RespostaInvalida de formato, que nao muda repetindo. Esgotou: sobe o ultimo
    ErroTransitorio, ou um ErroTransitorio no lugar do erro de rede."""
    ultimo: Optional[BaseException] = None
    for i in range(max(1, tentativas)):
        try:
            return fn()
        except httpx.HTTPStatusError as e:
            if not _retentavel(e.response.status_code):
                raise
            ultimo = e
        except RespostaInvalida as e:
            if not isinstance(e, PaginaDeErro):
                raise  # formato fora do esperado: repetir na hora nao muda nada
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
    erro com HTTP 200, por exemplo) -> PaginaDeErro."""
    if not resp.content.strip():
        raise PaginaDeErro(f"{contexto}: resposta vazia (HTTP {resp.status_code}) onde se esperava JSON")
    try:
        return resp.json()
    except ValueError as e:
        raise PaginaDeErro(f"{contexto}: resposta nao e JSON (HTTP {resp.status_code}: {_amostra(resp)!r})") from e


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
    erro = PaginaDeErro if _envelope_de_erro(corpo) else RespostaInvalida
    raise erro(f"{contexto}: JSON sem a lista '{chave}' ({_resumo_corpo(corpo)})")


def _envelope_de_erro(corpo) -> bool:
    """{'status': 500, 'error': ...} / {'erro': ...}: o servidor avisou um erro."""
    if not isinstance(corpo, dict):
        return False
    st = corpo.get("status")
    if isinstance(st, int) and not isinstance(st, bool) and st >= 400:
        return True
    return any(corpo.get(k) for k in ("error", "erro", "errors", "exception"))


_CHAVES_TOTAL = ("qtd_registros", "qtdRegistros", "totalRegistros", "totalElements", "total_registros")


def total_json(corpo, ignora: Optional[str] = None) -> Optional[int]:
    """Total de registros informado pela API (quando ela informa). `ignora`: a
    chave do tamanho de pagina do pedido (ex.: qtdRegistros) — se a resposta a
    ecoar, nao e o total (seria lida uma pagina so, sem aviso)."""
    if not isinstance(corpo, dict):
        return None
    for k in _CHAVES_TOTAL:
        if k == ignora:
            continue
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
    - API que ignora 'pagina' e devolve sempre o mesmo bloco (a 2a pagina repete
      a 1a): para; se esse bloco veio com exatamente o tamanho pedido (limite
      do servidor, com mais linhas que nao ha como pedir) = RespostaInvalida.
      A 1a repetida MAIS adiante = a API deu a volta depois do fim: e o fim.
    - 4xx logo depois de uma pagina curta (sem total): a API recusa pagina alem
      do fim em vez de responder vazia — e o fim.
    - exige_linhas: lista vazia ja na 1a pagina = PaginaDeErro (fontes que
      sempre tem registros e que respondem vazio quando o pedido nao serve)."""
    ctx = contexto or url
    pagina, recebidas, total, primeira, tam1, anterior, curta = 1, 0, None, None, 0, None, False
    while True:
        if pagina > MAX_PAGINAS:
            raise RespostaInvalida(f"{ctx}: paginacao passou de {MAX_PAGINAS} paginas sem terminar")
        try:
            resp = requisicao(client, "GET", url,
                              params={**(params or {}), chave_pagina: pagina, chave_tamanho: tamanho},
                              tentativas=tentativas, contexto=f"{ctx} (pagina {pagina})")
        except httpx.HTTPStatusError as e:
            if curta and total is None and 400 <= e.response.status_code < 500:
                log.info("%s: HTTP %d na pagina %d, depois de uma pagina curta — fim da lista",
                         ctx, e.response.status_code, pagina)
                return
            raise
        corpo = [] if resp.status_code == 204 else json_de(resp, f"{ctx} (pagina {pagina})")
        linhas = lista_json(corpo, chave, f"{ctx} (pagina {pagina})")
        if total is None:
            total = total_json(corpo, ignora=chave_tamanho)
        de_total = f" de {total}" if total is not None else ""
        if pagina > 1 and linhas and linhas[0] == primeira:
            if total is not None and recebidas < total:
                raise RespostaInvalida(
                    f"{ctx}: a pagina {pagina} repetiu a 1a com {recebidas}{de_total} registros lidos")
            if pagina == 2 and tam1 == tamanho:
                raise RespostaInvalida(
                    f"{ctx}: a pagina 2 repetiu a 1a ({recebidas} registros lidos); a API parece limitar "
                    f"a resposta a {tam1} linhas e nao pagina o resto")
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
                raise PaginaDeErro(
                    f"{ctx}: pagina {pagina} veio vazia com {recebidas}{de_total} registros (resposta truncada)")
            if pagina == 1 and exige_linhas:
                raise PaginaDeErro(f"{ctx}: lista vazia (esta fonte sempre tem registros)")
            return
        if pagina == 1:
            primeira, tam1 = linhas[0], len(linhas)
        anterior = linhas[0]
        curta = len(linhas) < tamanho
        yield from linhas
        recebidas += len(linhas)
        if total is not None and recebidas >= total:
            return
        pagina += 1
        pausa(pausa_paginas)
