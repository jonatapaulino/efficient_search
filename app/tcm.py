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

from app import coletores_comum as comum
from app import config, http_client
from app.erros import ErroTransitorio, PaginaDeErro, RespostaInvalida

log = logging.getLogger(__name__)

_PAUSA_PROGRESSO = 1  # segundos entre leituras do progresso da exportacao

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
    # o filtro do portal oferece 2009+, mas so ha dados a partir de out/2015
    return comum.meses((2015, 10))


def _num(v: str):
    """'9,328.00' (meses recentes) ou '1.641,70' (anos antigos) -> float.
    O separador decimal e o que aparece por ultimo; o que nao e numero fica
    como texto. Com um separador so, '1.500' continua 1.5, como sempre foi: o
    portal escreve dinheiro com 2 casas nos dois formatos, e ler '1.500' como
    milhar mudaria os campos de 3 casas (ex.: quantidades) e os numeros dos
    arquivos ja coletados."""
    s = v.strip()
    if s.rfind(",") > s.rfind("."):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return v.strip()


def _decodifica(conteudo: bytes) -> str:
    """CSV exportado: UTF-8 (com ou sem BOM) ou, se nao for UTF-8 valido,
    Windows-1252/Latin-1 — antes errors='replace' trocava os acentos por '�'
    em silencio."""
    try:
        return conteudo.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        texto = conteudo.decode("cp1252")
    except UnicodeDecodeError:
        texto = conteudo.decode("latin-1")
    log.info("TCM-PA: CSV nao esta em UTF-8 — lido como Windows-1252/Latin-1")
    return texto


def _csv(client, ano: int, mes: int) -> str:
    return exporta_csv(client, "REMUNERACAO_CONS", "REMUNERACAO_CONS.php", {
        "var_tipo_servidor": 0, "var_meses": mes, "var_ano": ano,
        "var_order_by_atual": "FUN_NOME ASC", "var_nome": "",
    })


def _get(client, url: str, ctx: str, **kw):
    return comum.requisicao(client, "GET", url, contexto=ctx, **kw)


def _achar(padrao: str, texto: str, ctx: str, o_que: str) -> str:
    """Grupo 1 da regex; ausente = a pagina nao e a esperada (RespostaInvalida),
    nao um AttributeError sem explicacao."""
    m = re.search(padrao, texto)
    if not m:
        raise PaginaDeErro(f"{ctx}: {o_que} nao encontrado na pagina")
    return m.group(1)


def exporta_csv(client, app: str, pagina_grade: str = "", params: Optional[dict] = None) -> str:
    """Exportacao CSV nativa de uma grade Scriptcase (app = pasta em /portalsc/)."""
    url_app = f"{BASE}/portalsc/{app}"
    ctx = f"TCM-PA {app}"
    pagina = _get(client, f"{url_app}/{pagina_grade}", ctx, params=params or {}).text
    if 'name="Fexport"' not in pagina:
        raise PaginaDeErro(f"TCM-PA: grade {app} sem exportacao")
    init = _achar(r'name="script_case_init" value="(\d+)"', pagina, ctx, "script_case_init")
    fexp = pagina[pagina.find('name="Fexport"'):]
    token = html.unescape(_achar(r'name="csrf_token" value="([^"]*)"', fexp, ctx, "csrf_token"))
    return _baixa_export(client, app, init, token, rotulos=False)


def _baixa_export(client, app: str, init: str, token: Optional[str] = None,
                  rotulos: bool = False, referer: Optional[str] = None) -> str:
    """Passos 2-4 da exportacao: export_ctrl -> gera o arquivo -> progresso -> CSV.
    Status HTTP conferido em todos; resposta fora do esperado -> RespostaInvalida."""
    url_app = f"{BASE}/portalsc/{app}"
    ctx = f"TCM-PA {app} (exportacao)"
    h = {"Referer": referer} if referer else {}
    dados = {
        "nmgp_opcao": "csv", "nm_delim_line": "1", "nm_delim_col": "1", "nm_delim_dados": "1",
        "nm_label_csv": "S" if rotulos else "N", "nmgp_password": "", "SC_module_export": "grid",
        "script_case_init": init, "nm_grid_submit": "1",
    }
    if token is not None:
        dados["csrf_token"] = token
    ctrl = comum.requisicao(client, "POST", f"{url_app}/{app}_export_ctrl.php", data=dados, headers=h,
                            contexto=ctx).text
    gera = html.unescape(_achar(r'["\'](index\.php\?nmgp_opcao=csv[^"\']+)', ctrl, ctx, "link de geracao do CSV"))
    progresso = _achar(r"(/portalsc/_lib/tmp/sc_pb_\w+\.txt)", ctrl, ctx, "arquivo de progresso")
    _get(client, f"{url_app}/{gera}", ctx, headers=h)
    for _ in range(600):
        p = comum.json_de(_get(client, f"{BASE}{progresso}", ctx, headers=h), f"{ctx} progresso")
        if not isinstance(p, dict):
            raise PaginaDeErro(f"{ctx}: progresso fora do formato")
        if p.get("complete"):
            if not p.get("link"):
                raise ErroTransitorio(f"TCM-PA: exportacao sem arquivo ({p.get('message')})")
            r = _get(client, f"{BASE}{p['link']}", ctx, headers=h)
            texto = _decodifica(r.content)
            if re.match(r"\s*<(!doctype|html|\?xml|head|body)", texto[:200], re.IGNORECASE):
                raise PaginaDeErro(f"{ctx}: o 'CSV' baixado e uma pagina HTML (erro do portal)")
            return texto
        time.sleep(_PAUSA_PROGRESSO)
    raise TimeoutError("TCM-PA: exportacao CSV nao terminou")


def pesquisa_csv(client, app: str, campos: dict) -> str:
    """Grades com tela de pesquisa (ex.: PORTAL_DESPESAS_WS_GRID): preenche o
    form F1 da pesquisa, carrega a grade por ajax (ajax_navigate/inicio) e
    exporta o CSV com cabecalho. O site exige o Referer da pagina de pesquisa;
    sem ele a grade volta vazia. Pagina de pesquisa sem o form F1 (erro com
    HTTP 200) -> RespostaInvalida: antes seguia com o form vazio e exportava
    uma grade vazia ('sem dados')."""
    url_app = f"{BASE}/portalsc/{app}"
    ctx = f"TCM-PA {app}"
    init = _achar(r"script_case_init=(\d+)", _get(client, f"{url_app}/", ctx).text, ctx, "script_case_init")
    ref = f"{url_app}/index.php?nmgp_opcao=pesq&script_case_init={init}"
    pesq = _get(client, ref, ctx).text
    i = pesq.find('<FORM name="F1"')
    if i < 0:
        raise PaginaDeErro(f"{ctx}: pagina de pesquisa sem o formulario F1")
    form = pesq[i:pesq.find("</FORM>", i)]
    dados = {}
    for tag in re.findall(r"<(?:INPUT|input|SELECT|select)[^>]*>", form):
        nome = re.search(r"name=['\"]?([A-Za-z_0-9]+)", tag)
        if not nome or nome.group(1) in dados or nome.group(1).startswith(("nmgp_save", "NM_filters")):
            continue
        valor = re.search(r"value=['\"]([^'\"]*)", tag)
        dados[nome.group(1)] = html.unescape(valor.group(1)) if valor else ""
    dados.update({k: str(v) for k, v in campos.items()})
    comum.requisicao(client, "POST", f"{url_app}/", data=dados, headers={"Referer": ref}, contexto=ctx)
    comum.requisicao(client, "POST", f"{url_app}/index.php", contexto=ctx,
                     headers={"Referer": ref, "X-Requested-With": "XMLHttpRequest"},
                     data={"nmgp_opcao": "ajax_navigate", "script_case_init": init,
                           "opc": "inicio", "parm": "save_grid"})
    return _baixa_export(client, app, init, rotulos=True, referer=ref)


def _registros(texto: str) -> Iterator[dict]:
    """CSV com cabecalho -> dicts (nomes de coluna normalizados). A exportacao
    e pedida com rotulos: arquivo sem a linha de cabecalho (vazio) e erro do
    portal -> RespostaInvalida, nao 'sem dados' (so o cabecalho = sem linhas)."""
    linhas = _linhas_csv(texto)
    cab = next(linhas, None)
    if not cab or not any(c.strip() for c in cab):
        raise PaginaDeErro("TCM-PA: CSV exportado sem a linha de cabecalho (arquivo vazio)")
    nomes = [_slug(c) for c in cab]
    for campos in linhas:
        if campos and any(x.strip() for x in campos):
            yield {nomes[i]: (campos[i].strip() if i < len(campos) else "") for i in range(len(nomes))}


def _slug(s: str) -> str:
    return comum.slug(s, "coluna")


def _linhas_csv(texto: str) -> Iterator[list[str]]:
    import csv
    import io

    yield from csv.reader(io.StringIO(texto), delimiter=";", quotechar='"')


def folha_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if not _meu(siglas):
        return
    ano, mes = recorte["ano"], recorte["mes"]

    def _baixa():
        with http_client.new_client(timeout=300) as c:
            return _csv(c, ano, mes)

    # a exportacao inteira de novo (sessao nova) quando a falha e passageira;
    # esgotou -> ErroTransitorio (antes subia o erro cru, as vezes nao retriavel)
    texto = comum.tentar(_baixa, tentativas=3, espera=5, contexto=f"TCM-PA folha {ano}/{mes:02d}")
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
    if not n:  # todas as notas desde 2004 (~35 mil): exportacao vazia e erro, nao 'sem dados'
        raise RespostaInvalida("TCM-PA empenhos: a exportacao veio sem nenhuma nota")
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

    def _baixa():
        with http_client.new_client(timeout=600) as c:
            return pesquisa_csv(c, "PORTAL_DESPESAS_WS_GRID", {"ano": ano})

    texto = comum.tentar(_baixa, tentativas=3, espera=5, contexto=f"TCM-PA despesas {ano}")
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
