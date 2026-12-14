"""Assembleia Legislativa do Estado do Para (ALEPA) — portal da transparencia.

As paginas de alepa.pa.gov.br/Transparencia sao iframes de paineis DevExpress
Dashboard hospedados em alepa.quartertec.com.br. A API do painel e publica (sem
login/cookie) e devolve a grade inteira, todos os anos, numa chamada:
  GET /api/dashboard/data?dashboardId=dashboardNN&itemId=<grade>

SOMENTE leitura (GET de dados). Nunca chamar as rotas de edicao do painel.

Formato da resposta: ItemData.DataStorageDTO tem EncodeMaps (valores distintos
de cada dimensao) e Slices; na fatia com mais chaves, cada linha e
"[i0,i1,...]" (indices nos EncodeMaps, -1 = vazio) -> {pos: valor da medida}.
ViewModel.Columns diz a ordem, o titulo e o DataId de cada coluna.

Faltam: diarias dos servidores (dashboard54, depende de parametro) e receitas
(dashboard51, depende de filtro de ano)."""

import html
import json
import logging
import re
from datetime import datetime
from typing import Iterator, Optional

import httpx
from celery.exceptions import SoftTimeLimitExceeded

from app import coletores_comum as comum
from app import config, http_client
from app.erros import ErroTransitorio, PaginaDeErro, RespostaInvalida

log = logging.getLogger(__name__)

BASE = config.ALEPA_DASH_BASE
ALEPA_SIGLA = "ALEPA"
_H = {"Accept": "application/json", "Referer": f"{BASE}/Portal/VisualizarDashboard"}

# unidades gestoras que aparecem nas grades (coluna "Cód. UG")
UGS = {
    "010101": ("ALEPA", "Assembleia Legislativa do Estado do Pará"),
    "010102": ("PSSP-ALEPA", "Plano de Seguridade Social dos Parlamentares (ALEPA)"),
    "010103": ("FRTPA", "Fundação Rádio e Televisão da ALEPA (010103)"),
    "060201": ("FRTPA", "Fundação Rádio e Televisão da ALEPA (060201)"),
    "090201": ("FELEPA", "Fundo/Escola do Legislativo (FELEPA)"),
    "840221": ("IGEPPS ALEPA", "IGEPPS — Fundo Financeiro da ALEPA"),
}

# slug -> (dashboardId, itemId da grade)
PAINEIS = {
    "alepa_despesas": ("dashboard55", "gridDashboardItem8"),        # empenhos 2014+
    "alepa_pagamentos": ("dashboard60", "gridDashboardItem1"),      # ordem cronologica
    "alepa_verba_indenizatoria": ("dashboard57", "gridDashboardItem2"),
    "alepa_diarias_deputados": ("dashboard58", "gridDashboardItem2"),
    "alepa_contratos": ("dashboard52", "gridDashboardItem1"),
    "alepa_licitacoes": ("dashboard59", "gridDashboardItem2"),
    "alepa_terceirizados": ("dashboard62", "gridDashboardItem1"),
    "alepa_obras": ("dashboard53", "gridDashboardItem6"),
    "alepa_diarias": ("dashboard54", "gridDashboardItem1"),        # diarias (servidores e deputados)
}
# parametros obrigatorios de alguns paineis (sem eles a grade volta vazia)
PARAMETROS = {
    "alepa_diarias": [{"name": "SomenteDeputados", "value": "False", "type": "System.Boolean",
                       "allowMultiselect": False, "selectAll": False}],
}

_DATA_ISO = re.compile(r"^(\d{4}-\d{2}-\d{2})T00:00:00(\.0+)?$")


def alepa_orgaos(ano=None, mes=None) -> list[dict]:
    vistos, out = set(), []
    for sigla, nome in UGS.values():
        if sigla not in vistos:
            vistos.add(sigla)
            out.append({"sigla": sigla, "orgao": nome.split(" (0")[0]})
    return out


def _get(client, dash: str, item: str, extra: Optional[dict] = None) -> dict:
    """extra: 'parameters' / 'query' (JSON) no formato do cliente DevExpress.
    5xx/429/rede: novas tentativas; resposta que nao e a grade -> RespostaInvalida."""
    params = {"dashboardId": dash, "itemId": item}
    for k, v in (extra or {}).items():
        params[k] = v if isinstance(v, str) else json.dumps(v)
    ctx = f"ALEPA painel {dash}/{item}"
    r = comum.requisicao(client, "GET", f"{BASE}/api/dashboard/data", params=params, headers=_H,
                         tentativas=4, espera=3, contexto=ctx)
    j = comum.json_de(r, ctx)
    _confere_grade(j, ctx)
    return j


def _confere_grade(j, ctx: str) -> None:
    """A resposta tem o formato da grade DevExpress (ItemData.DataStorageDTO
    com EncodeMaps/Slices e ViewModel.Columns)? Senao e pagina/JSON de erro."""
    try:
        st = j["ItemData"]["DataStorageDTO"]
        ok = (isinstance(st["EncodeMaps"], dict) and isinstance(st["Slices"], list)
              and isinstance(j["ViewModel"]["Columns"], list))
    except (KeyError, TypeError):
        ok = False
    if not ok:
        raise RespostaInvalida(f"{ctx}: resposta fora do formato da grade (sem ItemData/ViewModel)")


def _valor(v):
    if isinstance(v, str):
        m = _DATA_ISO.match(v)
        if m:
            return m.group(1)
    return v


def linhas_grade(j: dict) -> Iterator[dict]:
    """Decodifica a resposta de uma grade DevExpress em dicts (titulo -> valor).
    Grade bem formada sem fatias = sem linhas (lista vazia da propria fonte)."""
    _confere_grade(j, "ALEPA painel")
    st = j["ItemData"]["DataStorageDTO"]
    mapas = st["EncodeMaps"]
    colunas = j["ViewModel"]["Columns"]
    fatias = [s for s in st["Slices"] if s["KeyIds"]]
    if not fatias:
        return
    fatia = max(fatias, key=lambda s: len(s["KeyIds"]))
    chaves, medidas = fatia["KeyIds"], fatia["ValueIds"]
    link = next((c for c in colunas if c.get("UriPattern") and c.get("DataAttributeId")), None)
    for k, v in fatia["Data"].items():
        rec = {}
        for i, idx in enumerate(_indices(k)):
            rec[chaves[i]] = mapas[chaves[i]][idx] if idx >= 0 else None
        for did, pos in medidas.items():
            rec[did] = v.get(str(pos))
        linha = {c["Caption"]: _valor(rec.get(c.get("DataId"))) for c in colunas}
        if link and rec.get(link["DataAttributeId"]) is not None:
            linha["link"] = link["UriPattern"].replace("{0}", str(rec[link["DataAttributeId"]]))
        yield linha


def _indices(chave: str) -> list[int]:
    return [int(x) for x in chave.strip("[]").split(",") if x.strip()]


def _coluna_ug(linha: dict) -> Optional[str]:
    for k in linha:
        if k.replace(".", "").lower().startswith("cód ug") or k.lower().startswith("cod ug"):
            return k
    return None


def _iter(slug: str):
    dash, item = PAINEIS[slug]

    def iter_rows(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
        quer = {str(s).upper() for s in siglas} if siglas else None
        with http_client.new_client(timeout=300) as c:
            extra = {"parameters": PARAMETROS[slug]} if slug in PARAMETROS else None
            j = _get(c, dash, item, extra)
        n = 0
        for linha in linhas_grade(j):
            col = _coluna_ug(linha)
            sigla = UGS.get(str(linha.get(col)), (ALEPA_SIGLA,))[0] if col else ALEPA_SIGLA
            if quer and sigla.upper() not in quer:
                continue
            n += 1
            yield {"ug_sigla": sigla, **linha}
        log.info("ALEPA %s: %d linhas", slug, n)

    return iter_rows


ITERS = {slug: _iter(slug) for slug in PAINEIS}



# --------------------------------------------------------- receitas (ano)
# dashboard51 "Repasses Recebidos": a grade so tem Mes (sem ano) e soma todos os
# anos; aplica-se o filtro mestre do combo de ano e abre-se cada mes (DrillDown)
# para ter a descricao de cada repasse. So a UG ALEPA (010101) aparece aqui.
_DIM_ANO_REC = {"@DataMember": "AnoFiltro", "@Name": "Ano", "@SortOrder": "Descending",
                "@DefaultId": "DataItem0", "@ItemType": "Dimension"}


def receitas_periods() -> list[dict]:
    return [{"ano": a, "mes": None} for a in range(2021, datetime.now().year + 1)]  # combo: 2021+


def receitas_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if siglas and ALEPA_SIGLA not in {str(s).upper() for s in siglas}:
        return
    ano = str(recorte["ano"])
    filtro = [{"dimensions": [_DIM_ANO_REC], "values": [[ano]]}]
    with http_client.new_client(timeout=300) as c:
        meses = _get(c, "dashboard51", "gridDashboardItem1", {"query": {"Filter": filtro}})
        nomes = meses["ItemData"]["DataStorageDTO"]["EncodeMaps"].get("DataItem0", [])
        for mes in nomes:
            j = _get(c, "dashboard51", "gridDashboardItem1",
                     {"query": {"Filter": filtro, "DrillDown": [str(mes)]}})
            for linha in linhas_grade(j):
                desc = next((v for k, v in linha.items() if k.lower().startswith("descri")), None)
                yield {"ug_sigla": ALEPA_SIGLA, "ano": int(ano), "mes": mes,
                       "descricao": desc, "valor": linha.get("Valor")}

# ------------------------------------------------------------ folha (SIGEP)
# A pagina "Remuneracao de Pessoal" e um iframe do SIGEP:
#   POST frame_servidores.php (anoref=AA, mes=MM, b_nome='%') -> lista paginada
#   (20 por pagina; links "&pg=N" com os filtros ja codificados);
#   cada nome abre detalhecc.php (rendimentos, descontos, liquido).
# Sao ~3.400 servidores por mes: os detalhes saem em paralelo (ALEPA_SIGEP_CONCURRENCY).
# Tempo por mes: de ~45 s a ~7 min, conforme o SIGEP esteja rapido ou lento.
SIGEP = config.ALEPA_SIGEP_BASE.rstrip("/")
_RE_TR = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_RE_TD = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_RE_DET = re.compile(r'href="(detalhecc\.php[^"]+)"')
_RE_PG = re.compile(r"href='(/transp/frame_servidores\.php\?[^']*&pg=)\d+'")
_RE_CAB = re.compile(r"<b>\s*([^<:]+):\s*</b>([^<]*)")
_RE_CEL = re.compile(r"<td[^>]*>(.*?)</td>", re.S)


def folha_periods() -> list[dict]:
    # o SIGEP oferece 2023+; mes 13 = 13o salario (entra quando dezembro chega)
    return comum.meses((2023, 1), com_13=True)


def _texto(h: str) -> str:
    return comum.texto_html(h).strip('"').strip()


_MAX_PAGINAS_LISTA = 2000  # ~3.400 servidores / 20 por pagina = ~170
# marcas de pagina de erro do PHP/banco (nunca e "lista vazia")
_RE_ERRO_PAGINA = re.compile(r"fatal error|parse error|warning:|mysqli?_|sql syntax|exception|erro ao|"
                             r"nao foi possivel|service unavailable|bad gateway")


def _lista_vazia_legitima(h: str) -> bool:
    """1a pagina da lista sem nenhum servidor: so vale como 'sem dados' se nao
    ha marca de erro e a pagina e a propria lista (aviso de 'nenhum registro',
    ou o cabecalho Matricula/Lotacao, ou o formulario de busca) — pagina em
    branco ou de erro com HTTP 200 nao."""
    texto = comum.sem_acento(_texto(h)).lower()
    if _RE_ERRO_PAGINA.search(texto):
        return False
    return (comum.aviso_sem_dados(texto) or ("matricula" in texto and "lotacao" in texto)
            or bool(re.search(r"name=['\"]?b_nome", h, re.IGNORECASE)))


def _lista(client, ano: int, mes: int) -> list[dict]:
    """Todas as linhas (matricula, nome, cargo, lotacao, link do detalhe).
    Status HTTP conferido (5xx/429 com novas tentativas). Lista sem linhas so
    vale se a 1a pagina e a propria lista sem servidores (ver
    _lista_vazia_legitima); pagina seguinte vazia = erro (antes uma pagina de
    erro sumia com os servidores dela). Os links de pagina sao lidos em TODAS
    as paginas (a navegacao pode mostrar so uma janela de numeros), nao so na 1a."""
    url = f"{SIGEP}/transp/frame_servidores.php"
    ctx = f"ALEPA folha {ano}/{mes:02d}"
    pagina = comum.requisicao(client, "POST", url, contexto=ctx,
                              data={"anoref": f"{ano % 100:02d}", "mes": f"{mes:02d}", "b_nome": "%"}).text
    out = []

    def _le(h) -> int:
        n = 0
        for tr in _RE_TR.findall(h):
            tds = _RE_TD.findall(tr)
            det = _RE_DET.search(tr)
            if len(tds) >= 4 and det:
                out.append({"matricula": _texto(tds[0]), "nome": _texto(tds[1]),
                            "cargo": _texto(tds[2]), "lotacao": _texto(tds[3]),
                            "_det": html.unescape(det.group(1))})
                n += 1
        return n

    if not _le(pagina):
        if _lista_vazia_legitima(pagina):
            log.info("%s: lista de servidores vazia", ctx)
            return []
        raise PaginaDeErro(f"{ctx}: lista de servidores sem nenhuma linha e sem cara de lista (pagina de erro?)")
    base = _RE_PG.search(pagina)
    prefixo = html.unescape(base.group(1)) if base else None
    conhecidas = {int(x) for x in re.findall(r"&pg=(\d+)'", pagina)} if base else set()
    lidas = {0}
    while conhecidas - lidas:
        if len(lidas) > _MAX_PAGINAS_LISTA:
            raise RespostaInvalida(f"{ctx}: mais de {_MAX_PAGINAS_LISTA} paginas na lista de servidores")
        pg = min(conhecidas - lidas)
        lidas.add(pg)
        h = comum.requisicao(client, "GET", f"{SIGEP}{prefixo}{pg}", contexto=f"{ctx} (pagina {pg})").text
        if not _le(h):
            raise PaginaDeErro(f"{ctx}: a pagina {pg} da lista de servidores veio vazia")
        conhecidas |= {int(x) for x in re.findall(r"&pg=(\d+)'", h)}
    vistos, unicos = set(), []
    for r in out:  # a ultima pagina pode repetir a primeira
        if r["_det"] not in vistos:
            vistos.add(r["_det"])
            unicos.append(r)
    return unicos


def _detalhe(client, link: str) -> dict:
    """Cabecalho '<b>ROTULO: </b> valor <br>' + tabela de pares rotulo/valor.
    Detalhe sem nenhum valor em R$ E sem o cabecalho do servidor (ou com marca
    de erro) = pagina de erro com HTTP 200 -> RespostaInvalida: antes o servidor
    ia para o CSV sem remuneracao. Ficha com cabecalho e sem valores (servidor
    sem remuneracao no mes) entra como esta — nao derruba o mes inteiro."""
    h = comum.requisicao(client, "GET", f"{SIGEP}/transp/{link}", contexto=f"ALEPA folha detalhe {link}").text
    campos = {}
    for rotulo, valor in _RE_CAB.findall(h):
        campos[_slug(rotulo)] = _texto(valor)
    valores = 0
    for tr in _RE_TR.findall(h):
        celulas = [x for x in (_texto(c) for c in _RE_CEL.findall(tr)) if x]
        if len(celulas) == 2 and celulas[1].startswith("R$"):
            campos.setdefault(_slug(celulas[0]), _brl(celulas[1]))
            valores += 1
    if not valores:
        if not campos or _RE_ERRO_PAGINA.search(comum.sem_acento(_texto(h)).lower()):
            raise PaginaDeErro(f"ALEPA folha: detalhe sem nenhum valor em R$ ({link}): pagina de erro?")
        log.warning("ALEPA folha: detalhe %s sem nenhum valor em R$ (so o cabecalho)", link)
    return campos


def _brl(v: str):
    n = comum.numero(v, decimal=",")
    return n if n is not None else v.strip()


def _slug(s: str) -> str:
    return comum.slug(s)


# ficha que falhou na 1a passada (429/503/pagina de erro passageiros) e
# repetida no fim, uma por vez e com pausa — antes uma ficha entre ~3.400
# derrubava o mes inteiro, e cada nova tentativa refazia todas. Muitas falhas
# na 1a passada = o SIGEP esta fora: sobe na hora (a tarefa tenta mais tarde).
ALEPA_PAUSA_REPESCAGEM = 2.0


def _max_repescagem(total: int) -> int:
    return max(20, total // 20)


def folha_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if siglas and ALEPA_SIGLA not in {str(s).upper() for s in siglas}:
        return
    from concurrent.futures import ThreadPoolExecutor

    ano, mes = recorte["ano"], recorte["mes"]

    def _linha(base: dict, det: dict) -> dict:
        linha = {"ug_sigla": ALEPA_SIGLA, "ano": ano, "mes": mes,
                 **{k: v for k, v in base.items() if k != "_det"}}
        for k, v in det.items():
            if not linha.get(k):  # a lista as vezes vem sem cargo
                linha[k] = v
        return linha

    with http_client.new_client(timeout=120) as c:
        lista = _lista(c, ano, mes)

        def _detalhe_ou_erro(r):
            try:
                return _detalhe(c, r["_det"]), None
            except SoftTimeLimitExceeded:
                raise
            except (ErroTransitorio, httpx.HTTPError) as e:
                return None, e

        pendentes = []
        with ThreadPoolExecutor(max_workers=max(1, config.ALEPA_SIGEP_CONCURRENCY)) as ex:
            detalhes = ex.map(_detalhe_ou_erro, lista)
            try:
                for base, (det, erro) in zip(lista, detalhes):
                    if erro is None:
                        yield _linha(base, det)
                        continue
                    pendentes.append(base)
                    if len(pendentes) > _max_repescagem(len(lista)):
                        raise erro
            finally:
                # erro, cancelamento ou limite de tempo da tarefa: cancela os
                # detalhes ainda na fila (senao o pool esperaria todos terminarem)
                detalhes.close()
        if pendentes:
            log.warning("ALEPA folha %d/%02d: %d ficha(s) falharam; tentando de novo uma a uma",
                        ano, mes, len(pendentes))
        for base in pendentes:
            comum.pausa(ALEPA_PAUSA_REPESCAGEM)
            yield _linha(base, _detalhe(c, base["_det"]))  # falhou de novo: sobe (o mes falha)
    log.info("ALEPA folha %d/%02d: %d servidores", ano, mes, len(lista))


# ------------------------------------- quadro de pessoal e estagiarios (SIGEP)
# Tabelas simples paginadas por GET (&pg=N, base 0), sem filtro de periodo.
_RE_TH = re.compile(r"<th[^>]*>(.*?)</th>", re.S)


def _tabela_sigep(arquivo: str) -> Iterator[dict]:
    """Status HTTP conferido. 1a pagina sem o cabecalho da tabela (pagina de
    erro) -> RespostaInvalida, salvo o aviso de 'nenhum registro'; tabela so
    com o cabecalho e sem outras paginas = vazia de fato. Pagina seguinte sem
    linhas -> RespostaInvalida: antes uma pagina de erro dava 'novos=0' e
    encerrava a tabela pela metade. Pagina que so repete linhas ja lidas = fim
    (o SIGEP repete a ultima)."""
    url = f"{SIGEP}/transp/{arquivo}"
    ctx = f"ALEPA {arquivo}"
    vistos = set()
    with http_client.new_client(timeout=120) as c:
        pg, ultima, cab = 0, 0, None
        while pg <= ultima:
            h = comum.requisicao(c, "GET", url if pg == 0 else f"{url}?nb=&cb=&lt=&pg={pg}",
                                 contexto=f"{ctx} (pagina {pg})").text
            ultima = max([ultima, *[int(x) for x in re.findall(r"&pg=(\d+)", h)]])
            if cab is None:
                cab = [_slug(_texto(x)) for x in _RE_TH.findall(h)]
                if not cab:
                    if comum.aviso_sem_dados(_texto(h)):
                        return
                    raise PaginaDeErro(f"{ctx}: pagina sem o cabecalho da tabela (pagina de erro?)")
            linhas = novos = 0
            for tr in _RE_TR.findall(h):
                tds = [_texto(x) for x in _RE_TD.findall(tr)]
                if len(tds) != len(cab):
                    continue
                linhas += 1
                linha = dict(zip(cab, tds))
                chave = tuple(tds)
                if chave in vistos:
                    continue
                vistos.add(chave)
                novos += 1
                for k, v in linha.items():
                    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", v):
                        d, m, a = v.split("/")
                        linha[k] = f"{a}-{m}-{d}"
                yield {"ug_sigla": ALEPA_SIGLA, **linha}
            if not linhas:
                if pg == 0 and ultima == 0 and not _RE_ERRO_PAGINA.search(comum.sem_acento(_texto(h)).lower()):
                    return  # cabecalho da tabela presente e nenhuma linha: tabela vazia
                raise PaginaDeErro(f"{ctx}: a pagina {pg} veio sem linhas (pagina de erro?)")
            if not novos and pg > 0:
                break  # so repetiu linhas ja lidas: fim da tabela
            pg += 1


def quadro_pessoal_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not siglas or ALEPA_SIGLA in {str(s).upper() for s in siglas}:
        yield from _tabela_sigep("frame_relacaopessoal.php")


def estagiarios_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not siglas or ALEPA_SIGLA in {str(s).upper() for s in siglas}:
        yield from _tabela_sigep("frame_estagio.php")
