"""Tribunal de Contas dos Municipios do Para (TCM-PA) — portal da transparencia.

Sistema Scriptcase ("portalsc") em https://www.tcmpa.tc.br/portalsc/. Sem login:
a grade REMUNERACAO_CONS recebe ano/mes na URL e tem exportacao CSV nativa.

Fluxo da exportacao (o mesmo do botao "CSV" do navegador):
 1. GET  REMUNERACAO_CONS.php?var_ano=&var_meses=...  -> script_case_init + csrf_token
 2. POST REMUNERACAO_CONS_export_ctrl.php (form Fexport) -> link "index.php?nmgp_opcao=csv..."
    e o arquivo de progresso /portalsc/_lib/tmp/sc_pb_<id>.txt
 3. GET  esse index.php (gera o arquivo no servidor)
 4. le o progresso ate complete=true -> 'link' do CSV em /portalsc/_lib/tmp/
O estado fica na sessao PHP (cookie), entao tudo usa o mesmo client.

Datasets: tcm_folha (mes), tcm_empenhos (snapshot), tcm_despesas (ano),
tcm_diarias (snapshot), tcm_pagamentos (snapshot), tcm_receitas (ano)."""

import html
import logging
import re
import time
from datetime import datetime
from typing import Iterator, Optional

from app import config, http_client

log = logging.getLogger(__name__)

TCM_SIGLA = "TCM-PA"
BASE = config.TCM_BASE.rstrip("/")
APP = f"{BASE}/portalsc/REMUNERACAO_CONS"

# colunas da grade, na ordem do CSV (que vem sem cabecalho). Ids no HTML:
# fun_nome, cargo, vb, gratcargo, fgrat, gratpessoal, abonoperm, deduclegais,
# redutor, liquido. "C. Comissao" aparece no titulo da grade, mas nao vem nos dados.
COLUNAS_FOLHA = [
    "nome", "cargo", "venc_referencia", "gratif_cargo", "f_gratificada",
    "gratif_pessoais", "abono_permanencia", "deducoes_legais", "redutor_constitucional",
    "remun_liquida",
]
_RE_SITUACAO = re.compile(r'title="([^"]*)"')
_RE_TAG = re.compile(r"<[^>]+>")


def tcm_orgaos(ano=None, mes=None) -> list[dict]:
    return [{"sigla": TCM_SIGLA, "orgao": "Tribunal de Contas dos Municípios do Estado do Pará"}]


def _meu(siglas) -> bool:
    return not siglas or TCM_SIGLA in {str(s).upper() for s in siglas}


def folha_periods() -> list[dict]:
    hoje = datetime.now()
    return [
        {"ano": a, "mes": m}
        for a in range(2015, hoje.year + 1)
        for m in range(1, 13)
        # o filtro do portal oferece 2009+, mas so ha dados a partir de out/2015
        if (2015, 10) <= (a, m) <= (hoje.year, hoje.month)
    ]


def _num(v: str):
    """'9,328.00' (meses recentes) ou '1.641,70' (anos antigos) -> float.
    O separador decimal e o que aparece por ultimo."""
    s = v.strip()
    if s.rfind(",") > s.rfind("."):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return v.strip()


def _csv(client, ano: int, mes: int) -> str:
    return exporta_csv(client, "REMUNERACAO_CONS", "REMUNERACAO_CONS.php", {
        "var_tipo_servidor": 0, "var_meses": mes, "var_ano": ano,
        "var_order_by_atual": "FUN_NOME ASC", "var_nome": "",
    })


def exporta_csv(client, app: str, pagina_grade: str = "", params: Optional[dict] = None) -> str:
    """Exportacao CSV nativa de uma grade Scriptcase (app = pasta em /portalsc/)."""
    url_app = f"{BASE}/portalsc/{app}"
    pagina = client.get(f"{url_app}/{pagina_grade}", params=params or {}).text
    if 'name="Fexport"' not in pagina:
        raise RuntimeError(f"TCM-PA: grade {app} sem exportacao")
    init = re.search(r'name="script_case_init" value="(\d+)"', pagina).group(1)
    fexp = pagina[pagina.find('name="Fexport"'):]
    token = html.unescape(re.search(r'name="csrf_token" value="([^"]*)"', fexp).group(1))
    return _baixa_export(client, app, init, token, rotulos=False)


def _baixa_export(client, app: str, init: str, token: Optional[str] = None,
                  rotulos: bool = False, referer: Optional[str] = None) -> str:
    """Passos 2-4 da exportacao: export_ctrl -> gera o arquivo -> progresso -> CSV."""
    url_app = f"{BASE}/portalsc/{app}"
    h = {"Referer": referer} if referer else {}
    dados = {
        "nmgp_opcao": "csv", "nm_delim_line": "1", "nm_delim_col": "1", "nm_delim_dados": "1",
        "nm_label_csv": "S" if rotulos else "N", "nmgp_password": "", "SC_module_export": "grid",
        "script_case_init": init, "nm_grid_submit": "1",
    }
    if token is not None:
        dados["csrf_token"] = token
    ctrl = client.post(f"{url_app}/{app}_export_ctrl.php", data=dados, headers=h).text
    gera = html.unescape(re.search(r'["\'](index\.php\?nmgp_opcao=csv[^"\']+)', ctrl).group(1))
    progresso = re.search(r"(/portalsc/_lib/tmp/sc_pb_\w+\.txt)", ctrl).group(1)
    client.get(f"{url_app}/{gera}", headers=h)
    for _ in range(600):
        p = client.get(f"{BASE}{progresso}", headers=h).json()
        if p.get("complete"):
            if not p.get("link"):
                raise RuntimeError(f"TCM-PA: exportacao sem arquivo ({p.get('message')})")
            r = client.get(f"{BASE}{p['link']}", headers=h)
            r.raise_for_status()
            return r.content.decode("utf-8", errors="replace")
        time.sleep(1)
    raise TimeoutError("TCM-PA: exportacao CSV nao terminou")


def pesquisa_csv(client, app: str, campos: dict) -> str:
    """Grades com tela de pesquisa (ex.: PORTAL_DESPESAS_WS_GRID): preenche o
    form F1 da pesquisa, carrega a grade por ajax (ajax_navigate/inicio) e
    exporta o CSV com cabecalho. O site exige o Referer da pagina de pesquisa;
    sem ele a grade volta vazia."""
    url_app = f"{BASE}/portalsc/{app}"
    init = re.search(r"script_case_init=(\d+)", client.get(f"{url_app}/").text).group(1)
    ref = f"{url_app}/index.php?nmgp_opcao=pesq&script_case_init={init}"
    pesq = client.get(ref).text
    i = pesq.find('<FORM name="F1"')
    form = pesq[i:pesq.find("</FORM>", i)]
    dados = {}
    for tag in re.findall(r"<(?:INPUT|input|SELECT|select)[^>]*>", form):
        nome = re.search(r"name=['\"]?([A-Za-z_0-9]+)", tag)
        if not nome or nome.group(1) in dados or nome.group(1).startswith(("nmgp_save", "NM_filters")):
            continue
        valor = re.search(r"value=['\"]([^'\"]*)", tag)
        dados[nome.group(1)] = html.unescape(valor.group(1)) if valor else ""
    dados.update({k: str(v) for k, v in campos.items()})
    client.post(f"{url_app}/", data=dados, headers={"Referer": ref})
    client.post(f"{url_app}/index.php", headers={"Referer": ref, "X-Requested-With": "XMLHttpRequest"},
                data={"nmgp_opcao": "ajax_navigate", "script_case_init": init,
                      "opc": "inicio", "parm": "save_grid"})
    return _baixa_export(client, app, init, rotulos=True, referer=ref)


def _registros(texto: str) -> Iterator[dict]:
    """CSV com cabecalho -> dicts (nomes de coluna normalizados)."""
    linhas = _linhas_csv(texto)
    cab = next(linhas, None)
    if not cab:
        return
    nomes = [_slug(c) for c in cab]
    for campos in linhas:
        if campos and any(x.strip() for x in campos):
            yield {nomes[i]: (campos[i].strip() if i < len(campos) else "") for i in range(len(nomes))}


def _slug(s: str) -> str:
    import unicodedata

    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_") or "coluna"


def _linhas_csv(texto: str) -> Iterator[list[str]]:
    import csv
    import io

    yield from csv.reader(io.StringIO(texto), delimiter=";", quotechar='"')


def folha_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    ano, mes = recorte["ano"], recorte["mes"]
    ultimo = None
    for tentativa in range(3):
        try:
            with http_client.new_client(timeout=300) as c:
                texto = _csv(c, ano, mes)
            break
        except Exception as e:
            ultimo = e
            time.sleep(5 * (tentativa + 1))
    else:
        raise ultimo
    n = 0
    for campos in _linhas_csv(texto):
        if not campos or not any(x.strip() for x in campos):
            continue
        bruto_nome = campos[0]
        sit = _RE_SITUACAO.search(bruto_nome)
        linha = {"ano": ano, "mes": mes,
                 "situacao": html.unescape(sit.group(1)) if sit else None}
        for i, col in enumerate(COLUNAS_FOLHA):
            v = campos[i] if i < len(campos) else ""
            if i == 0:
                v = html.unescape(_RE_TAG.sub("", v)).strip()
            linha[col] = v.strip() if i < 2 else _num(v)
        n += 1
        yield linha
    log.info("TCM-PA folha %d/%02d: %d linhas", ano, mes, n)


# ------------------------------------------------- notas de empenho (snapshot)
# Grade grid_NOTAS_EMPENHO_ORIGINAIS_POR_DATA: todas as notas desde 2004 numa
# exportacao so (~35 mil linhas, ~40 s). A coluna de valor vem vazia no proprio
# portal; o valor so aparece na pagina de cada nota (coluna 'link').
_RE_NOTA = re.compile(r"var_nota_empenho=([^'\"&]+)")


def empenhos_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    with http_client.new_client(timeout=600) as c:
        texto = exporta_csv(c, "grid_NOTAS_EMPENHO_ORIGINAIS_POR_DATA")
    n = 0
    for campos in _linhas_csv(texto):
        if len(campos) < 4:
            continue
        data, benef, total, nota_html = campos[:4]
        m = _RE_NOTA.search(nota_html)
        nota = m.group(1) if m else html.unescape(_RE_TAG.sub("", nota_html)).strip()
        d, mm, a = (data.split("/") + ["", "", ""])[:3]
        n += 1
        yield {
            "data_empenho": f"{a}-{mm}-{d}" if a else data,
            "ano": int(a) if a.isdigit() else None,
            "nota_empenho": nota,
            "beneficiario": benef.strip(),
            "total_pagamento": _num(total) if total.strip() else None,
            "link": (f"{BASE}/portalsc/CTRL_NOTA_DE_EMPENHO/CTRL_NOTA_DE_EMPENHO.php"
                     f"?var_nota_empenho={nota}") if m else None,
        }
    log.info("TCM-PA empenhos: %d linhas", n)


# ------------------------------------------------ despesas por empenho (ano)
# PORTAL_DESPESAS_WS_GRID: um registro por empenho/liquidacao, com credor,
# CNPJ, fonte, funcao, natureza e valores (empenho, reforco, anulacao,
# liquidacao, pagamentos). Filtro "Exercicio" = ano.
_VALORES_DESP = ("valor", "reforco", "anulacao", "liquidacao")


def despesas_periods() -> list[dict]:
    # o portal so tem 2015 e 2020 em diante (2016-2019 vem vazio)
    return [{"ano": a, "mes": None} for a in [2015, *range(2020, datetime.now().year + 1)]]


def despesas_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    ano = recorte["ano"]
    ultimo = None
    for tentativa in range(3):
        try:
            with http_client.new_client(timeout=600) as c:
                texto = pesquisa_csv(c, "PORTAL_DESPESAS_WS_GRID", {"ano": ano})
            break
        except Exception as e:
            ultimo = e
            time.sleep(5 * (tentativa + 1))
    else:
        raise ultimo
    n = 0
    for r in _registros(texto):
        for k, v in list(r.items()):
            if k.startswith(_VALORES_DESP):
                r[k] = _num(v) if v else None
            elif k == "data_do_empenho" and v.count("/") == 2:
                d, m, a = v.split("/")
                r[k] = f"{a}-{m}-{d}"
        n += 1
        yield r
    log.info("TCM-PA despesas %d: %d linhas", ano, n)


# -------------------------------------- diarias e ordem cronologica (snapshot)
_RE_DATA_BR = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")


def _normaliza(r: dict, numericos: tuple) -> dict:
    """Datas dd/mm/aaaa -> aaaa-mm-dd; colunas numericas -> float."""
    for k, v in list(r.items()):
        m = _RE_DATA_BR.match(v or "")
        if m:
            r[k] = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
        elif k in numericos:
            r[k] = _num(v) if v else None
    return r


def _snapshot_pesquisa(app: str, numericos: tuple, rotulo: str) -> Iterator[dict]:
    with http_client.new_client(timeout=600) as c:
        texto = pesquisa_csv(c, app, {})
    n = 0
    for r in _registros(texto):
        n += 1
        yield _normaliza(r, numericos)
    log.info("TCM-PA %s: %d linhas", rotulo, n)


def diarias_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    """PORTAL_DIARIAS_SERVIDORES_AUX: todas as diarias pagas a servidores."""
    if _meu(siglas):
        yield from _snapshot_pesquisa("PORTAL_DIARIAS_SERVIDORES_AUX", ("qte_diarias", "valor"), "diarias")


def pagamentos_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    """PORTAL_DESP_PAG_ORDEM_CRONOL_GRID: ordem cronologica de pagamentos."""
    if _meu(siglas):
        yield from _snapshot_pesquisa("PORTAL_DESP_PAG_ORDEM_CRONOL_GRID",
                                      ("pagamentos", "anulacao", "total"), "pagamentos")


# ---------------------------------------------------------- receitas (ano)
# PORTAL_DASH_REC_ABA: receita por mes, descricao, fonte e UG (inclui o repasse
# do duodecimo, multas, rendimentos e o fundo de modernizacao), desde 2020.
_VALORES_REC = ("orcamento_inicial_previsto_r", "orcamento_atualizado_r", "realizado_r", "a_realizar_r")


def receitas_periods() -> list[dict]:
    return [{"ano": a, "mes": None} for a in range(2020, datetime.now().year + 1)]


def receitas_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    with http_client.new_client(timeout=600) as c:
        texto = pesquisa_csv(c, "PORTAL_DASH_REC_ABA", {"ano": recorte["ano"]})
    for r in _registros(texto):
        yield _normaliza(r, _VALORES_REC)
