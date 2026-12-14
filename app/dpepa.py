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
from datetime import datetime
from typing import Iterator, Optional

from app import coletores_comum as comum
from app import config, http_client
from app.erros import PaginaDeErro, RespostaInvalida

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
    """GET/POST com novas tentativas para 5xx/429/rede (a API oscila); outro
    4xx sobe na hora. HTTP 204 -> None (a API diz que nao ha nada). Corpo que
    nao e JSON -> RespostaInvalida."""
    ctx = f"DPE-PA {caminho}"
    resp = comum.requisicao(client, metodo, f"{BASE}{caminho}", headers=_H, tentativas=4, espera=2,
                            contexto=ctx, **kw)
    if resp.status_code == 204:
        return None
    return comum.json_de(resp, ctx)


def _plano(row: dict) -> dict:
    """Linha de CSV: listas/objetos aninhados viram texto JSON."""
    return {
        k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
        for k, v in row.items()
    }


def _inteiro(v) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _paginado(client, metodo, caminho, params=None, corpo=None, chave=None) -> Iterator[dict]:
    """Percorre as paginas (page/size) ate `last`. `chave`: onde esta a pagina
    no JSON (None = raiz; 'notasEmpenho' nas despesas).

    Cada resposta tem de ser uma pagina do Spring (lista 'content' + 'last' ou
    'totalPages'); fora disso -> RespostaInvalida. Antes um JSON de erro virava
    'zero linhas' e uma pagina sem 'last' encerrava a coleta. Pagina vazia que
    nao e a ultima, ou fim com menos registros que 'totalElements', tambem e
    RespostaInvalida (resposta truncada). Sem nada so vale com HTTP 204,
    'content' vazio na pagina 0 ou a chave da pagina nula na pagina 0."""
    ctx = f"DPE-PA {caminho}"
    page, recebidas = 0, 0
    while True:
        if page >= comum.MAX_PAGINAS:
            raise RespostaInvalida(f"{ctx}: paginacao passou de {comum.MAX_PAGINAS} paginas sem terminar")
        kw = {"params": {**(params or {}), "page": page, "size": PAGINA}}
        if corpo is not None:
            kw["json"] = corpo
        j = _req(client, metodo, caminho, **kw)
        if j is None:  # HTTP 204
            if page == 0:
                return
            raise PaginaDeErro(f"{ctx}: pagina {page} sem conteudo (HTTP 204) no meio da paginacao")
        if chave:
            if not isinstance(j, dict) or chave not in j:
                raise RespostaInvalida(f"{ctx}: resposta sem '{chave}' ({comum._resumo_corpo(j)})")
            pag = j[chave]
            if pag is None and page == 0:
                log.info("%s: '%s' nulo — sem registros no periodo", ctx, chave)
                return
        else:
            pag = j
        if not isinstance(pag, dict) or not isinstance(pag.get("content"), list):
            raise RespostaInvalida(f"{ctx}: pagina {page} fora do formato (sem a lista 'content')")
        itens = pag["content"]
        total = _inteiro(pag.get("totalElements"))
        last = pag.get("last")
        if not isinstance(last, bool):
            paginas = _inteiro(pag.get("totalPages"))
            if paginas is None:
                raise RespostaInvalida(f"{ctx}: pagina {page} sem 'last' nem 'totalPages'")
            last = page + 1 >= paginas
        if not itens and not last:
            raise PaginaDeErro(f"{ctx}: a pagina {page} veio vazia sem ser a ultima")
        yield from itens
        recebidas += len(itens)
        if last:
            if total is not None and recebidas < total:
                raise RespostaInvalida(
                    f"{ctx}: paginacao terminou com {recebidas} de {total} registros (resposta truncada)")
            return
        page += 1


# ---------------------------------------------------------------- folha
def _meses(ano_ini: int) -> list[dict]:
    return comum.meses((ano_ini, 1))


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
                raise RespostaInvalida(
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
