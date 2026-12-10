"""Defensoria Publica do Estado do Para (DPE-PA) — portal da transparencia.

API JSON publica do proprio portal (sem login/captcha), hospedada pela Prodepa:
  https://services.defensoria.pa.def.br/api-transparencia/v2   (Swagger em /v3/api-docs)

SOMENTE leituras: GET e os POST de *busca* (que recebem so filtros). A mesma API
tem POST/PUT/DELETE administrativos (ex.: /despesas/upload-from-json,
/clcc/contratoCelebrado) que NUNCA devem ser chamados por aqui.

Datasets: dpepa_folha (mes), dpepa_despesas (mes, notas de empenho nominais),
dpepa_licitacoes, dpepa_convenios, dpepa_contratos (snapshot), dpepa_receitas (ano)."""

import json
import logging
import time
from datetime import datetime
from typing import Iterator, Optional

from app import config, http_client

log = logging.getLogger(__name__)

DPEPA_SIGLA = "DPE-PA"
BASE = config.DPEPA_API_BASE
PAGINA = 1000
_H = {
    "Accept": "application/json",
    "Origin": "https://www.defensoria.pa.def.br",
    "Referer": "https://www.defensoria.pa.def.br/",
}
TIPOS_LICITACAO = ["LICITACAO", "DISPENSA", "INEXIGIBILIDADE", "ATA_ADESAO"]


def dpepa_orgaos(ano=None, mes=None) -> list[dict]:
    return [{"sigla": DPEPA_SIGLA, "orgao": "Defensoria Pública do Estado do Pará"}]


def _meu(siglas) -> bool:
    return not siglas or DPEPA_SIGLA in {str(s).upper() for s in siglas}


def _req(client, metodo: str, caminho: str, **kw):
    """GET/POST com novas tentativas (a API oscila)."""
    ultimo = None
    for tentativa in range(4):
        try:
            resp = client.request(metodo, f"{BASE}{caminho}", headers=_H, **kw)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            ultimo = e
            time.sleep(2 * (tentativa + 1))
    raise ultimo


def _plano(row: dict) -> dict:
    """Linha de CSV: listas/objetos aninhados viram texto JSON."""
    return {
        k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
        for k, v in row.items()
    }


def _paginado(client, metodo, caminho, params=None, corpo=None, chave=None) -> Iterator[dict]:
    """Percorre as paginas (page/size) ate `last`. `chave`: onde esta a pagina
    no JSON (None = raiz; 'notasEmpenho' nas despesas)."""
    page = 0
    while True:
        kw = {"params": {**(params or {}), "page": page, "size": PAGINA}}
        if corpo is not None:
            kw["json"] = corpo
        j = _req(client, metodo, caminho, **kw)
        pag = j.get(chave) if chave else j
        itens = (pag or {}).get("content") or []
        yield from itens
        if not itens or (pag or {}).get("last", True):
            return
        page += 1


# ---------------------------------------------------------------- folha
def _meses(ano_ini: int) -> list[dict]:
    hoje = datetime.now()
    return [
        {"ano": a, "mes": m}
        for a in range(ano_ini, hoje.year + 1)
        for m in range(1, 13)
        if (a, m) <= (hoje.year, hoje.month)
    ]


def folha_periods() -> list[dict]:
    return _meses(2010)  # a API tem folha desde 2010


MESES_ABREV = ["JAN", "FEV", "MAR", "ABR", "MAI", "JUN", "JUL", "AGO", "SET", "OUT", "NOV", "DEZ"]


def mes_api(mes: int) -> int:
    """A API de remuneracao da Defensoria usa o mes de 0 a 11 (enum MesType):
    janeiro = 0, dezembro = 11. Mandar 1..12 desloca tudo um mes (e 12 da erro 400)."""
    return mes - 1


def folha_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    esperado = MESES_ABREV[recorte["mes"] - 1]
    with http_client.new_client(timeout=180) as c:
        for r in _paginado(c, "POST", "/ggp/remuneracao/busca",
                           corpo={"mes": mes_api(recorte["mes"]), "ano": recorte["ano"]}):
            # trava: a propria linha diz de que mes e — nunca gravar um mes sob o nome de outro
            if str(r.get("mes") or "").upper()[:3] != esperado or str(r.get("ano")) != str(recorte["ano"]):
                raise RuntimeError(
                    f"Folha DPE-PA: pedi {esperado}/{recorte['ano']} e a API devolveu {r.get('mes')}/{r.get('ano')}")
            yield _plano({k: v for k, v in r.items() if k not in
                          ("createdBy", "createdDate", "lastModifiedBy", "lastModifiedDate", "ativo")})


# ------------------------------------------------------- despesas (empenhos)
def despesas_periods() -> list[dict]:
    return _meses(2020)  # a API de despesas tem dados desde 2020


def despesas_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    ano, mes = recorte["ano"], recorte["mes"]
    ultimo = (datetime(ano + (mes == 12), mes % 12 + 1, 1) - datetime(ano, mes, 1)).days
    params = {"ano": ano, "periodoInicial": f"01/{mes:02d}/{ano}",
              "periodoFinal": f"{ultimo:02d}/{mes:02d}/{ano}"}
    with http_client.new_client(timeout=180) as c:
        for r in _paginado(c, "GET", "/prodepa/consultardespesas", params=params, chave="notasEmpenho"):
            yield _plano(r)


# ------------------------------------------------------------ receitas (ano)
def receitas_periods() -> list[dict]:
    return [{"ano": a, "mes": None} for a in range(2020, datetime.now().year + 1)]


def receitas_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    with http_client.new_client(timeout=120) as c:
        for r in _paginado(c, "POST", "/nuplan/receitaPrevista/busca", corpo={"exercicio": str(recorte["ano"])}):
            yield _plano(r)


# ------------------------------------------------- snapshots (sem periodo)
def licitacoes_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    with http_client.new_client(timeout=120) as c:
        for tipo in TIPOS_LICITACAO:
            for r in _paginado(c, "POST", "/licitacao/busca", params={"tipos": tipo}, corpo={}):
                anexos = r.get("anexos") or []
                linha = {k: v for k, v in r.items() if k != "anexos"}
                linha["qtd_anexos"] = len(anexos)
                linha["anexos"] = " | ".join(f"{a.get('titulo')} ({a.get('resourceUrl')})" for a in anexos)
                yield _plano(linha)


def convenios_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    with http_client.new_client(timeout=120) as c:
        for r in _paginado(c, "GET", "/clcc/instrumentos_juridico"):
            yield _plano(r)


def contratos_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    with http_client.new_client(timeout=120) as c:
        for r in _paginado(c, "POST", "/clcc/contratoCelebrado/busca", corpo={}):
            yield _plano(r)
