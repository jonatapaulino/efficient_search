"""Ministerio Publico do Estado do Para (MPPA) — portal da transparencia.

O portal (portaltransparencia.mppa.mp.br) e um "mashup" do Qlik Sense em modo
publico (QAP). Os dados vem do motor do Qlik por WebSocket (JSON-RPC), sem login:
  wss://portaltransparencia.mppa.mp.br/app/<id do app>
Os ids dos apps estao em /extensions/painel/config.js (bloco "Producao").

O calendario dos apps exige sempre um ano selecionado (e, no Contracheque, um
mes). Seleciona-se o periodo e monta-se um hipercubo de sessao com os campos da
tabela. (GetTableData nao serve: ignora selecoes e devolve as colunas fora da
ordem da lista de campos.)

SOMENTE leitura: OpenDoc, GetTablesAndKeys, selecoes e hipercubos de sessao
(nada e gravado no app).

Datasets: mppa_folha (mes); mppa_empenhos, mppa_pagamentos, mppa_diarias,
mppa_despesas, mppa_receitas (ano)."""

import json
import logging
import re
from datetime import datetime
from typing import Iterator, Optional

from celery.exceptions import SoftTimeLimitExceeded
from websocket import WebSocketException

from app import coletores_comum as comum
from app import config
from app.erros import ErroTransitorio, PaginaDeErro, RespostaInvalida

log = logging.getLogger(__name__)

MPPA_SIGLA = "MPPA"
WSS = config.MPPA_QLIK_WSS.rstrip("/")
ORIGEM = config.MPPA_QLIK_ORIGIN
APPS = {
    "orcamento": "a88b5cb7-be33-491a-afd6-c13bc753beb6",
    "contracheque": "caa3630e-6ff2-4ba7-829d-0df1c58dbdc2",
}
CELULAS = 10000  # limite de celulas por pagina do hipercubo

# folha: tabelas do app "Contracheque" (mesmas colunas) -> categoria
TABELAS_FOLHA = {
    "RemuneracaoTodosMembrosAtivos": "Membros ativos",
    "RemuneracaoTodosMembrosInativos": "Membros inativos",
    "RemuneracaoTodosServidoresAtivos": "Servidores ativos",
    "RemuneracaoTodosServidoresInativos": "Servidores inativos",
    "RemuneracaoTodosPensionistas": "Pensionistas",
}


def mppa_orgaos(ano=None, mes=None) -> list[dict]:
    return [{"sigla": MPPA_SIGLA, "orgao": "Ministério Público do Estado do Pará"}]


def _meu(siglas) -> bool:
    return not siglas or MPPA_SIGLA in {str(s).upper() for s in siglas}


def anos_periods() -> list[dict]:
    return [{"ano": a, "mes": None} for a in range(2015, datetime.now().year + 1)]


def _slug(s: str) -> str:
    return comum.slug(s)


class _SemValor(RuntimeError):
    """O painel nao tem o valor pedido (ex.: um ano que nao existe no app): sem dados, nao e erro."""


# falhas do motor/conexao que valem nova tentativa (e, esgotadas, sobem como
# ErroTransitorio): WebSocketException cobre timeout e conexao fechada. Resposta
# do motor fora do formato (ValueError/KeyError/TypeError/IndexError ao ler)
# tambem e repetida aqui, mas sobe como RespostaInvalida: a tarefa so tenta de
# novo uma vez (erro que se repete igual nao e passageiro).
_ERROS_FORMATO = (ValueError, KeyError, TypeError, IndexError)
_ERROS_QLIK = (ErroTransitorio, WebSocketException, OSError, RuntimeError, *_ERROS_FORMATO)


def _repeticoes(celula: dict) -> int:
    """Valor da medida Count(...) de uma linha do hipercubo: quantos registros
    iguais a linha representa (1 se a medida nao veio como inteiro >= 1)."""
    n = celula.get("qNum") if isinstance(celula, dict) else None
    if isinstance(n, (int, float)) and not isinstance(n, bool) and n == n and n >= 1 and float(n).is_integer():
        return int(n)
    return 1


class _Qlik:
    """Cliente minimo do motor do Qlik (JSON-RPC por WebSocket)."""

    def __init__(self, app: str):
        from websocket import create_connection

        self.ws = create_connection(f"{WSS}/app/{app}", timeout=180, origin=ORIGEM,
                                    header=["User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)"])
        self._id = 0
        self._qtr = None
        try:
            self.doc = self.rpc("OpenDoc", -1, [app])["qReturn"]["qHandle"]
        except BaseException:
            self.fecha()  # nao deixa a conexao aberta (o chamador nao recebe o objeto)
            raise

    def rpc(self, metodo: str, handle: int, params=None):
        self._id += 1
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": self._id, "method": metodo,
                                 "handle": handle, "params": params if params is not None else []}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == self._id:
                if "error" in m:
                    raise ErroTransitorio(f"Qlik {metodo}: {m['error']}")
                return m["result"]

    def _tabela(self, tabela: str) -> dict:
        if self._qtr is None:
            r = self.rpc("GetTablesAndKeys", self.doc,
                         [{"qcx": 1000, "qcy": 1000}, {"qcx": 0, "qcy": 0}, 30, True, False])
            self._qtr = r["qtr"]
        for t in self._qtr:
            if t["qName"] == tabela:
                return t
        raise RespostaInvalida(f"MPPA: tabela {tabela} nao existe no app")

    def campos(self, tabela: str) -> list[str]:
        return [f["qName"] for f in self._tabela(tabela)["qFields"]]

    def contador(self, tabela: str, campos: list[str]) -> Optional[str]:
        """Campo da propria tabela (nao e chave com outra tabela e nunca e nulo)
        para contar quantos registros cada linha do hipercubo representa. None
        se nao houver um campo seguro."""
        info = {f.get("qName"): f for f in self._tabela(tabela)["qFields"]}
        for c in campos:
            f = info.get(c) or {}
            linhas = f.get("qnRows")
            sem_nulo = f.get("qHasNull") is False or (isinstance(linhas, int) and f.get("qnNonNulls") == linhas)
            if f.get("qKeyType") == "NOT_KEY" and sem_nulo:
                return c
        return None

    def linhas_da_tabela(self, tabela: str) -> Optional[int]:
        """Total de registros da tabela no app (todos os periodos)."""
        n = self._tabela(tabela).get("qNoOfRows")
        return n if isinstance(n, int) and not isinstance(n, bool) else None

    def seleciona(self, campo: str, texto: str, numero=None):
        f = self.rpc("GetField", self.doc, [campo])["qReturn"]["qHandle"]
        v = {"qText": texto}
        if numero is not None:
            v.update({"qIsNumeric": True, "qNumber": numero})
        if not self.rpc("SelectValues", f, [[v], False, False])["qReturn"]:
            raise _SemValor(f"Qlik: nao selecionou {campo}={texto}")

    def hipercubo(self, campos: list[str], contador: Optional[str] = None) -> Iterator[list]:
        """Linhas (celulas dos `campos`) do hipercubo de sessao. Um hipercubo so
        de dimensoes devolve as COMBINACOES DISTINTAS de valores: dois registros
        100% iguais (ex.: duas parcelas iguais pagas ao mesmo favorecido no
        mesmo dia) viravam uma linha so. Com `contador`, a medida
        Count([contador]) diz quantos registros cada combinacao tem e a linha
        sai esse numero de vezes."""
        definicao = {
            "qDimensions": [{"qDef": {"qFieldDefs": [c]}, "qNullSuppression": False} for c in campos],
            "qInitialDataFetch": [], "qSuppressMissing": False, "qSuppressZero": False}
        if contador:
            definicao["qMeasures"] = [{"qDef": {"qDef": "Count([%s])" % contador.replace("]", "]]")}}]
        cubo = {"qInfo": {"qType": "coleta"}, "qHyperCubeDef": definicao}
        h = self.rpc("CreateSessionObject", self.doc, [cubo])["qReturn"]["qHandle"]
        total = self.rpc("GetLayout", h)["qLayout"]["qHyperCube"]["qSize"]["qcy"]
        largura = len(campos) + (1 if contador else 0)
        altura = max(1, CELULAS // largura)
        for topo in range(0, total, altura):
            pag = self.rpc("GetHyperCubeData", h, ["/qHyperCubeDef", [
                {"qTop": topo, "qLeft": 0, "qWidth": largura, "qHeight": altura}]])
            for linha in pag["qDataPages"][0]["qMatrix"]:
                if not contador:
                    yield linha
                    continue
                for _ in range(_repeticoes(linha[len(campos)] if len(linha) > len(campos) else {})):
                    yield linha[:len(campos)]

    def fecha(self):
        try:
            self.ws.close()
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            pass


def _valor(c: dict):
    n = c.get("qNum")
    if isinstance(n, (int, float)) and n == n and c.get("qText") not in (None, "-"):  # n == n: nao e NaN
        t = c.get("qText", "")
        if re.fullmatch(r"-?[\d.,]+", t):  # numero de verdade (nao data/codigo com letras)
            return int(n) if float(n).is_integer() and abs(n) < 1e15 and "," not in t else round(n, 2)
    t = c.get("qText")
    return None if t in (None, "-") else t


# identificadores que precisam ficar como texto (zeros a esquerda, mascaras)
_TEXTO = re.compile(r"cpf|cnpj|^mat$|matricula|protocolo|empenho|licitacao|contrato|^ug$|elemento")


def _texto(c: dict):
    t = c.get("qText")
    return None if t in (None, "-") else t


def _datas(linha: dict) -> dict:
    """Campos de data vem como numero de serie (dias desde 30/12/1899)."""
    from datetime import date, timedelta

    for k, v in linha.items():
        if "data" in k and isinstance(v, (int, float)) and 20000 < v < 80000:
            linha[k] = (date(1899, 12, 30) + timedelta(days=int(v))).isoformat()
    return linha


MESES = ["jan.", "fev.", "mar.", "abr.", "mai.", "jun.", "jul.", "ago.", "set.", "out.", "nov.", "dez."]


def _tabela(app: str, tabela: str, ano: int, mes: Optional[int] = None, prefixo: Optional[str] = None,
            extra: Optional[dict] = None) -> Iterator[dict]:
    """Linhas da tabela no ano (e mes) escolhidos. O calendario do app exige
    sempre um valor em 'Ano' (e, no Contracheque, em 'Mes'): seleciona-se o
    periodo e monta-se um hipercubo com todos os campos da tabela (exceto as
    chaves 'Ano Mes ...'), lido em paginas. Registros 100% iguais saem todos
    (contados pela medida Count de um campo seguro da tabela — ver
    _Qlik.hipercubo); sem campo seguro, saem uma vez so (aviso no log).
    Falha do motor/conexao (inclusive timeout e conexao fechada do WebSocket)
    sobe como ErroTransitorio."""
    for tentativa in range(3):
        q = None
        enviadas = 0
        try:
            q = _Qlik(APPS[app])
            q.seleciona("Ano", str(ano), ano)
            if mes:
                q.seleciona("Mês", MESES[mes - 1], mes)
            campos = [c for c in q.campos(tabela) if not c.startswith("Ano Mês")]
            contador = q.contador(tabela, campos)
            limite = q.linhas_da_tabela(tabela)
            if contador is None:
                log.warning("MPPA %s: sem campo seguro para contar repeticoes — linhas 100%% iguais "
                            "saem uma vez so", tabela)
            nomes = [_slug(c.split(".", 1)[1] if prefixo and c.startswith(prefixo + ".") else c)
                     for c in campos]
            for valores in q.hipercubo(campos, contador):
                enviadas += 1
                if limite is not None and enviadas > limite:
                    raise RespostaInvalida(
                        f"MPPA {tabela} {ano}/{mes or '-'}: mais linhas ({enviadas}) que a tabela inteira "
                        f"({limite}): contagem de repeticoes inconsistente")
                linha = {k: (_texto(v) if _TEXTO.search(k) else _valor(v)) for k, v in zip(nomes, valores)}
                yield {**(extra or {}), **_datas(linha)}
            log.info("MPPA %s %s/%s: %d linhas", tabela, ano, mes or "-", enviadas)
            return
        except _SemValor as e:
            # o painel nao tem esse ano/mes (ex.: 2019 nao existe no app): vira SEM_DADOS, sem insistir
            log.info("MPPA %s %s/%s: %s — sem dados no painel", tabela, ano, mes or "-", e)
            return
        except SoftTimeLimitExceeded:
            raise
        except RespostaInvalida as e:
            if not isinstance(e, PaginaDeErro):
                raise  # formato (ex.: tabela que nao existe no app): repetir nao muda nada
            if tentativa == 2 or enviadas:
                raise
            log.warning("MPPA %s: %s; tentando de novo", tabela, e)
            comum.pausa(5 * (tentativa + 1))
        except _ERROS_QLIK as e:
            # so tenta de novo se nada saiu ainda (senao duplicaria linhas); a
            # tarefa refaz a unidade inteira quando o erro sobe
            if tentativa == 2 or enviadas:
                if isinstance(e, ErroTransitorio):
                    raise
                erro = RespostaInvalida if isinstance(e, _ERROS_FORMATO) else ErroTransitorio
                raise erro(f"MPPA {tabela} {ano}/{mes or '-'}: {type(e).__name__}: {e}"[:300]) from e
            log.warning("MPPA %s: %s; tentando de novo", tabela, e)
            comum.pausa(5 * (tentativa + 1))
        finally:
            if q:
                q.fecha()


# ------------------------------------------------------------------ datasets
def folha_periods() -> list[dict]:
    return comum.meses((2015, 1))


def folha_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    for tabela, categoria in TABELAS_FOLHA.items():
        for linha in _tabela("contracheque", tabela, recorte["ano"], recorte["mes"], tabela,
                             {"categoria": categoria}):
            linha.pop("e_mail_membros", None)  # so existe numa das tabelas
            yield linha


def _simples(app, tabela, prefixo):
    def iter_rows(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
        if _meu(siglas):
            yield from _tabela(app, tabela, recorte["ano"], None, prefixo)
    return iter_rows


empenhos_iter = _simples("orcamento", "TBT_EmpenhosPagamentosFavorecido", "EmpenhosPagamentosFavorecido")
pagamentos_iter = _simples("orcamento", "TBT_OrdemCronologicaPagamentos", "OrdemCronologicaPagamento")
diarias_iter = _simples("orcamento", "TBT_DiariasPassagens", "DiariasPassagens")
despesas_iter = _simples("orcamento", "TBT_DespesaPorClassificacao", None)
receitas_iter = _simples("orcamento", "TBT_ReceitasProprias", None)
