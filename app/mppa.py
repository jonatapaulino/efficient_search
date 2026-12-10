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
import time
import unicodedata
from datetime import datetime
from typing import Iterator, Optional

from app import config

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
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


class _SemValor(RuntimeError):
    """O painel nao tem o valor pedido (ex.: um ano que nao existe no app): sem dados, nao e erro."""


class _Qlik:
    """Cliente minimo do motor do Qlik (JSON-RPC por WebSocket)."""

    def __init__(self, app: str):
        from websocket import create_connection

        self.ws = create_connection(f"{WSS}/app/{app}", timeout=180, origin=ORIGEM,
                                    header=["User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)"])
        self._id = 0
        self.doc = self.rpc("OpenDoc", -1, [app])["qReturn"]["qHandle"]

    def rpc(self, metodo: str, handle: int, params=None):
        self._id += 1
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": self._id, "method": metodo,
                                 "handle": handle, "params": params if params is not None else []}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == self._id:
                if "error" in m:
                    raise RuntimeError(f"Qlik {metodo}: {m['error']}")
                return m["result"]

    def campos(self, tabela: str) -> list[str]:
        r = self.rpc("GetTablesAndKeys", self.doc,
                     [{"qcx": 1000, "qcy": 1000}, {"qcx": 0, "qcy": 0}, 30, True, False])
        for t in r["qtr"]:
            if t["qName"] == tabela:
                return [f["qName"] for f in t["qFields"]]
        raise KeyError(f"MPPA: tabela {tabela} nao existe no app")

    def seleciona(self, campo: str, texto: str, numero=None):
        f = self.rpc("GetField", self.doc, [campo])["qReturn"]["qHandle"]
        v = {"qText": texto}
        if numero is not None:
            v.update({"qIsNumeric": True, "qNumber": numero})
        if not self.rpc("SelectValues", f, [[v], False, False])["qReturn"]:
            raise _SemValor(f"Qlik: nao selecionou {campo}={texto}")

    def hipercubo(self, campos: list[str]) -> Iterator[list]:
        cubo = {"qInfo": {"qType": "coleta"}, "qHyperCubeDef": {
            "qDimensions": [{"qDef": {"qFieldDefs": [c]}, "qNullSuppression": False} for c in campos],
            "qInitialDataFetch": [], "qSuppressMissing": False, "qSuppressZero": False}}
        h = self.rpc("CreateSessionObject", self.doc, [cubo])["qReturn"]["qHandle"]
        total = self.rpc("GetLayout", h)["qLayout"]["qHyperCube"]["qSize"]["qcy"]
        altura = max(1, CELULAS // len(campos))
        for topo in range(0, total, altura):
            pag = self.rpc("GetHyperCubeData", h, ["/qHyperCubeDef", [
                {"qTop": topo, "qLeft": 0, "qWidth": len(campos), "qHeight": altura}]])
            for linha in pag["qDataPages"][0]["qMatrix"]:
                yield linha

    def fecha(self):
        try:
            self.ws.close()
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
    chaves 'Ano Mes ...'), lido em paginas. Linhas 100% iguais viram uma so."""
    for tentativa in range(3):
        q = None
        enviadas = 0
        try:
            q = _Qlik(APPS[app])
            q.seleciona("Ano", str(ano), ano)
            if mes:
                q.seleciona("Mês", MESES[mes - 1], mes)
            campos = [c for c in q.campos(tabela) if not c.startswith("Ano Mês")]
            nomes = [_slug(c.split(".", 1)[1] if prefixo and c.startswith(prefixo + ".") else c)
                     for c in campos]
            for valores in q.hipercubo(campos):
                enviadas += 1
                linha = {k: (_texto(v) if _TEXTO.search(k) else _valor(v)) for k, v in zip(nomes, valores)}
                yield {**(extra or {}), **_datas(linha)}
            log.info("MPPA %s %s/%s: %d linhas", tabela, ano, mes or "-", enviadas)
            return
        except _SemValor as e:
            # o painel nao tem esse ano/mes (ex.: 2019 nao existe no app): vira SEM_DADOS, sem insistir
            log.info("MPPA %s %s/%s: %s — sem dados no painel", tabela, ano, mes or "-", e)
            return
        except (OSError, RuntimeError) as e:
            # so tenta de novo se nada saiu ainda (senao duplicaria linhas)
            if tentativa == 2 or enviadas:
                raise
            log.warning("MPPA %s: %s; tentando de novo", tabela, e)
            time.sleep(5 * (tentativa + 1))
        finally:
            if q:
                q.fecha()


# ------------------------------------------------------------------ datasets
def folha_periods() -> list[dict]:
    hoje = datetime.now()
    return [{"ano": a, "mes": m} for a in range(2015, hoje.year + 1) for m in range(1, 13)
            if (a, m) <= (hoje.year, hoje.month)]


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
