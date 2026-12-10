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
import time
from datetime import datetime
from typing import Iterator, Optional

from app import config, http_client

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
    """extra: 'parameters' / 'query' (JSON) no formato do cliente DevExpress."""
    ultimo = None
    params = {"dashboardId": dash, "itemId": item}
    for k, v in (extra or {}).items():
        params[k] = v if isinstance(v, str) else json.dumps(v)
    for tentativa in range(4):
        try:
            r = client.get(f"{BASE}/api/dashboard/data", params=params, headers=_H)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            ultimo = e
            time.sleep(3 * (tentativa + 1))
    raise ultimo


def _valor(v):
    if isinstance(v, str):
        m = _DATA_ISO.match(v)
        if m:
            return m.group(1)
    return v


def linhas_grade(j: dict) -> Iterator[dict]:
    """Decodifica a resposta de uma grade DevExpress em dicts (titulo -> valor)."""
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
    hoje = datetime.now()
    return [{"ano": a, "mes": m} for a in range(2023, hoje.year + 1)  # o SIGEP oferece 2023+
            for m in range(1, 14) if (a, min(m, 12)) <= (hoje.year, hoje.month)]


def _texto(h: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h))).strip().strip('"').strip()


def _lista(client, ano: int, mes: int) -> list[dict]:
    """Todas as linhas (matricula, nome, cargo, lotacao, link do detalhe)."""
    url = f"{SIGEP}/transp/frame_servidores.php"
    pagina = client.post(url, data={"anoref": f"{ano % 100:02d}", "mes": f"{mes:02d}", "b_nome": "%"}).text
    base = _RE_PG.search(pagina)
    paginas = sorted({int(x) for x in re.findall(r"&pg=(\d+)'", pagina)}) if base else []
    out = []

    def _le(h):
        for tr in _RE_TR.findall(h):
            tds = _RE_TD.findall(tr)
            det = _RE_DET.search(tr)
            if len(tds) >= 4 and det:
                out.append({"matricula": _texto(tds[0]), "nome": _texto(tds[1]),
                            "cargo": _texto(tds[2]), "lotacao": _texto(tds[3]),
                            "_det": html.unescape(det.group(1))})

    _le(pagina)
    for pg in paginas:
        if pg == 0:
            continue
        _le(client.get(f"{SIGEP}{html.unescape(base.group(1))}{pg}").text)
    vistos, unicos = set(), []
    for r in out:  # a ultima pagina pode repetir a primeira
        if r["_det"] not in vistos:
            vistos.add(r["_det"])
            unicos.append(r)
    return unicos


def _detalhe(client, link: str) -> dict:
    """Cabecalho '<b>ROTULO: </b> valor <br>' + tabela de pares rotulo/valor."""
    for tentativa in range(3):
        try:
            h = client.get(f"{SIGEP}/transp/{link}").text
            break
        except Exception:
            if tentativa == 2:
                raise
            time.sleep(2 * (tentativa + 1))
    campos = {}
    for rotulo, valor in _RE_CAB.findall(h):
        campos[_slug(rotulo)] = _texto(valor)
    for tr in _RE_TR.findall(h):
        celulas = [x for x in (_texto(c) for c in _RE_CEL.findall(tr)) if x]
        if len(celulas) == 2 and celulas[1].startswith("R$"):
            campos.setdefault(_slug(celulas[0]), _brl(celulas[1]))
    return campos


def _brl(v: str):
    s = v.replace("R$", "").strip().replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return v.strip()


def _slug(s: str) -> str:
    import unicodedata

    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


def folha_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if siglas and ALEPA_SIGLA not in {str(s).upper() for s in siglas}:
        return
    from concurrent.futures import ThreadPoolExecutor

    ano, mes = recorte["ano"], recorte["mes"]
    with http_client.new_client(timeout=120) as c:
        lista = _lista(c, ano, mes)
        with ThreadPoolExecutor(max_workers=max(1, config.ALEPA_SIGEP_CONCURRENCY)) as ex:
            detalhes = ex.map(lambda r: _detalhe(c, r["_det"]), lista)
            for base, det in zip(lista, detalhes):
                linha = {"ug_sigla": ALEPA_SIGLA, "ano": ano, "mes": mes,
                         **{k: v for k, v in base.items() if k != "_det"}}
                for k, v in det.items():
                    if not linha.get(k):  # a lista as vezes vem sem cargo
                        linha[k] = v
                yield linha
    log.info("ALEPA folha %d/%02d: %d servidores", ano, mes, len(lista))


# ------------------------------------- quadro de pessoal e estagiarios (SIGEP)
# Tabelas simples paginadas por GET (&pg=N, base 0), sem filtro de periodo.
_RE_TH = re.compile(r"<th[^>]*>(.*?)</th>", re.S)


def _tabela_sigep(arquivo: str) -> Iterator[dict]:
    url = f"{SIGEP}/transp/{arquivo}"
    vistos = set()
    with http_client.new_client(timeout=120) as c:
        pg, ultima, cab = 0, 0, None
        while pg <= ultima:
            h = c.get(url if pg == 0 else f"{url}?nb=&cb=&lt=&pg={pg}").text
            ultima = max([ultima, *[int(x) for x in re.findall(r"&pg=(\d+)", h)]])
            if cab is None:
                cab = [_slug(_texto(x)) for x in _RE_TH.findall(h)]
            novos = 0
            for tr in _RE_TR.findall(h):
                tds = [_texto(x) for x in _RE_TD.findall(tr)]
                if not cab or len(tds) != len(cab):
                    continue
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
            if not novos and pg > 0:
                break
            pg += 1


def quadro_pessoal_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not siglas or ALEPA_SIGLA in {str(s).upper() for s in siglas}:
        yield from _tabela_sigep("frame_relacaopessoal.php")


def estagiarios_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not siglas or ALEPA_SIGLA in {str(s).upper() for s in siglas}:
        yield from _tabela_sigep("frame_estagio.php")
