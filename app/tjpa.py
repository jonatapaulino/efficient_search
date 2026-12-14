"""Folha de pagamento do Tribunal de Justica do Para (TJPA).

Fonte: 'Consulta Remuneracao' do portal de transparencia do TJPA
  https://apps.tjpa.jus.br/csp/tjpa/cnj/transparenciaClientesV3TJPA.csp
A consulta e uma tabela HTML paginada (parametro `pag`, ~9 servidores por
pagina), sem captcha. O TJPA so publica alguns meses por ano (hoje: outubro,
novembro e dezembro; desde 2012). Mes sem publicacao responde "A consulta nao
esta disponivel p/ o periodo solicitado" — o coletor devolve zero linhas e a
unidade fica como SEM_DADOS.

Cada pagina leva ~6 s no servidor deles; as paginas de um mes sao pedidas em
paralelo (TJPA_CONCURRENCY, padrao 3) para o mes caber em ~20 min."""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Iterator, Optional

import httpx
from bs4 import BeautifulSoup

from app import coletores_comum as comum
from app import config, http_client
from app.erros import ErroTransitorio, PaginaDeErro, RespostaInvalida

log = logging.getLogger(__name__)

TJPA_SIGLA = "TJPA"
TJPA_URL = f"{config.TJPA_BASE}/csp/tjpa/cnj/consultaV3TJPA.csp"
TIPOS_FOLHA = {"1": "Normal", "2": "Suplementar"}
_INDISPONIVEL = "não está disponível"


def tjpa_periods() -> list[dict]:
    """Meses de 2012-09 ate hoje. O TJPA nao lista os meses publicados — mes
    sem dados vira SEM_DADOS depois de uma unica consulta."""
    return comum.meses((2012, 9))


def tjpa_orgaos(ano, mes) -> list[dict]:
    return [{"sigla": TJPA_SIGLA, "orgao": "Tribunal de Justiça do Estado do Pará"}]


def _pagina(client, ano: int, mes: int, tipo: str, pag: int) -> str:
    """HTML de uma pagina (5xx/429/rede com novas tentativas — o servidor deles
    oscila; 4xx sobe na hora)."""
    resp = comum.requisicao(
        client, "GET", TJPA_URL, tentativas=4, espera=2,
        params={"nome": "", "mes": mes, "ano": ano, "tipoFolha": tipo, "pI": "", "pag": pag},
        contexto=f"TJPA folha {ano}-{mes:02d} tipo {tipo} pagina {pag}",
    )
    return resp.content.decode("iso-8859-1")


def _numero(txt: str) -> Optional[float]:
    """'19.380,10' -> 19380.1"""
    return comum.numero(txt, decimal=",")


def _linhas(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for tr in soup.select("table.tabelaDados tr"):
        tds = tr.find_all("td")
        if len(tds) < 6:
            continue
        span = tds[1].find("span", class_="detalheServidor")
        out.append({
            "matricula": span.get("matr", "") if span else "",
            "id_servidor": span.get("data-id", "") if span else "",
            "nome": tds[1].get_text(" ", strip=True),
            "cargo_funcao": tds[2].get_text(" ", strip=True),
            "lotacao": tds[3].get_text(" ", strip=True),
            "bruto": _numero(tds[4].get_text()),
            "liquido": _numero(tds[5].get_text()),
        })
    return out


def tjpa_folha_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if siglas and TJPA_SIGLA not in {str(s).upper() for s in siglas}:
        return
    ano, mes = recorte["ano"], recorte["mes"]
    maximo = config.TJPA_MAX_PAGINAS  # 0 = todas (limite so p/ testes)
    with http_client.new_client(timeout=120) as client:
        for tipo, nome_tipo in TIPOS_FOLHA.items():
            html1 = _pagina(client, ano, mes, tipo, 1)
            if _INDISPONIVEL in html1:
                continue
            primeira = _linhas(html1)
            if not primeira:
                # sem servidores: so vale com a tabela vazia ou o aviso do proprio
                # site; outra pagina (erro com HTTP 200) nao e "sem dados"
                soup1 = BeautifulSoup(html1, "html.parser")
                if soup1.select_one("table.tabelaDados") is not None or comum.aviso_sem_dados(
                        comum.texto_html(html1)):
                    continue
                raise PaginaDeErro(
                    f"TJPA folha {ano}-{mes:02d} ({nome_tipo}): pagina 1 sem a tabela de servidores "
                    "e sem o aviso de 'nao disponivel'")
            paginas = max([int(p) for p in re.findall(r"pag=(\d+)", html1)] or [1])
            if maximo:
                paginas = min(paginas, maximo)
            log.info("TJPA folha %d-%02d (%s): %d paginas", ano, mes, nome_tipo, paginas)
            rodar = lambda pag: _linhas(_pagina(client, ano, mes, tipo, pag))  # noqa: E731
            registros = list(primeira)
            if paginas > 1:
                with ThreadPoolExecutor(max_workers=max(1, config.TJPA_CONCURRENCY)) as ex:
                    resto = list(ex.map(rodar, range(2, paginas + 1)))
                # O link da pagina 1 as vezes cita UMA pagina a mais que a ultima real
                # (dez/2023: diz 593, a 593 vem vazia e a 592 e a ultima). Vazia so no
                # FIM e normal — no maximo UMA; vazia no MEIO (ou varias no fim) e
                # falha de rede/servidor (tentar de novo).
                ultima = max((i for i, linhas in enumerate(resto) if linhas), default=-1)
                if any(not linhas for linhas in resto[: ultima + 1]):
                    raise ErroTransitorio("TJPA: pagina de folha veio vazia no meio (tentar de novo)")
                vazias_no_fim = len(resto) - (ultima + 1)
                if vazias_no_fim > 1:
                    raise RespostaInvalida(
                        f"TJPA: {vazias_no_fim} paginas de folha vazias no fim (esperado no maximo 1; "
                        f"a pagina 1 citou {paginas} paginas); tentar de novo")
                for linhas in resto[: ultima + 1]:
                    registros.extend(linhas)
            for r in registros:
                yield {"ano": ano, "mes": mes, "tipo_folha": nome_tipo, **r}


# ============ LICITACOES DO TJPA ============
# API JSON do proprio portal do tribunal (sem captcha): /api/licitacoes/anos,
# /abertas e /fechadas/<ano>. Cada item traz numero, modalidade, descricao,
# datas, edital e a lista de anexos. Os arquivos em si ficam em outro servidor
# (por IP, http) e nao sao baixados aqui — o CSV traz os nomes e links.
TJPA_API = f"{config.TJPA_PORTAL_BASE}/PortalExterno/api/licitacoes"


def _get_lic(client, caminho: str) -> list:
    """Lista da API de licitacoes ({'result': [...]} ou lista plana). 5xx/429/rede
    com novas tentativas; JSON sem a lista -> RespostaInvalida (antes um objeto
    de erro era percorrido como se fosse a lista). 'result' nulo/204 = vazio."""
    ctx = f"TJPA licitacoes/{caminho}"
    resp = comum.requisicao(client, "GET", f"{TJPA_API}/{caminho}", tentativas=4, espera=2, contexto=ctx)
    if resp.status_code == 204:
        return []
    corpo = comum.json_de(resp, ctx)
    if isinstance(corpo, dict) and "result" in corpo and corpo["result"] is None:
        return []
    return comum.lista_json(corpo, "result", ctx)


def tjpa_lic_periods() -> list[dict]:
    with http_client.new_client(timeout=60) as client:
        anos = _get_lic(client, "anos")
    if not anos:
        # o tribunal sempre tem anos de licitacoes: lista vazia (ou 'result' nulo)
        # faria a tarefa terminar "concluida" sem coletar nada
        raise PaginaDeErro("TJPA licitacoes/anos: a API nao listou nenhum ano")
    return [{"ano": int(a), "mes": None} for a in sorted(anos)]


def _ano_abertura(item: dict, datas: Optional[comum.ContaDatas] = None) -> Optional[int]:
    """Ano da data de abertura ('dd/mm/aaaa' ou ISO). Vazia ou fora do formato
    ('A definir') -> None: so aquele item fica de fora, com aviso no log — antes
    um item assim derrubava a unidade de todos os anos (a lista de abertas e a
    mesma em todos)."""
    datas = datas or comum.ContaDatas("TJPA licitacao aberta", "dataAbertura", estrito=False)
    ym = datas.mes(item)
    return ym[0] if ym else None


def tjpa_lic_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    if siglas and TJPA_SIGLA not in {str(s).upper() for s in siglas}:
        return
    ano = recorte["ano"]
    with http_client.new_client(timeout=90) as client:
        itens = [("Encerrada", i) for i in _get_lic(client, f"fechadas/{ano}")]
        # abertas podem ser de qualquer ano: entram no ano da data de abertura
        datas = comum.ContaDatas("TJPA licitacoes abertas", "dataAbertura", estrito=False)
        itens += [("Aberta", i) for i in _get_lic(client, "abertas") if _ano_abertura(i, datas) == ano]
        datas.confere()
    vistos = set()
    for situacao, it in itens:
        if it.get("id") in vistos:
            continue
        vistos.add(it.get("id"))
        anexos = it.get("anexos") or []
        yield {
            "ano": ano,
            "id": it.get("id"),
            "numero": it.get("numero"),
            "modalidade": it.get("modalidade"),
            "situacao": situacao,
            "descricao": " ".join(str(it.get("descricao") or "").split()),
            "data_abertura": it.get("dataAbertura"),
            "data_encerramento": it.get("dataEncerramento"),
            "edital": it.get("linkEdital"),
            "qtd_anexos": len(anexos),
            "anexos": " | ".join(f"{a.get('descricao')} ({a.get('link')})" for a in anexos),
            "qtd_comunicados": len(it.get("comunicados") or []),
        }


# ------------------------------------------- empenhos por credor (Thema GRP)
# A pagina "Consulta Pagamentos Empenho" do portal embute um componente da
# Thema (tjpa.thema.inf.br) que consulta uma API GraphQL com um token publico
# (usuario generico "portaltransparencia") escrito no proprio HTML da pagina,
# o mesmo que o navegador de qualquer visitante usa. O token e lido da pagina a
# cada coleta (nao fica fixo no codigo). Somente leitura: buscaEmpenhoCredor.
# Dados desde 2020. Unidades ("administracao"): TJPA, FRJ e FRC.
TJPA_EMP_PAGINA = (f"{config.TJPA_PORTAL_BASE}/PortalExterno/institucional/"
                   "Transparencia-Res.215-2015---CNJ/1626382-consulta-pagamentos-empenho.xhtml")
TJPA_EMP_API = f"{config.TJPA_THEMA_BASE}/infra/apigw/transparencia/bff/"
UNIDADES_EMP = {
    "TJPA": (1, "Tribunal de Justiça do Estado do Pará - 040101"),
    "FRJ": (2, "Fundo de Reaparelhamento do Judiciário - 040102"),
    "FRC": (3, "Fundo de Apoio ao Registro Civil do Estado - 040103"),
}
_Q_EMPENHOS = """query buscaEmpenhoCredor($criterio: FiltroEmpenhoCredor) {
  buscaEmpenhoCredor(criterio: $criterio) {
    result {
      sequencial administracao { codigo nome } exercicio numeroEmpenho dataEmpenho
      inscricao recurso destinacao credor { cpfCnpj inscricao nome }
      situacaoPagamento valorEmpenho valorAnulado valorLiquidado valorPago valorAPagar
      modalidadeLicitacao tipoLicitacao descricao valorOriginal valorReforco totalReforco
    }
  }
}"""
_MESES_EN = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def tjpa_emp_periods() -> list[dict]:
    return comum.meses((2020, 1))


def tjpa_emp_orgaos(ano=None, mes=None) -> list[dict]:
    return [{"sigla": s, "orgao": nome} for s, (_, nome) in UNIDADES_EMP.items()]


def _token_publico(client) -> str:
    h = comum.requisicao(client, "GET", TJPA_EMP_PAGINA, contexto="TJPA pagina de empenhos").text
    m = re.search(r'user-token="([^"]+)"', h)
    if not m:
        raise PaginaDeErro("TJPA: token publico nao encontrado na pagina de consulta")
    return m.group(1)


def _data_js(v) -> Optional[str]:
    """'Fri Nov 27 2026 00:00:00 GMT-0300 (...)' -> '2026-11-27'."""
    m = re.match(r"\w{3} (\w{3}) (\d{2}) (\d{4})", str(v or ""))
    return f"{m.group(3)}-{_MESES_EN.get(m.group(1), 0):02d}-{m.group(2)}" if m else v


def tjpa_emp_iter(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
    quer = {str(s).upper() for s in siglas} if siglas else set(UNIDADES_EMP)
    adm = [cod for s, (cod, _) in UNIDADES_EMP.items() if s in quer]
    if not adm:
        return
    sigla_de = {cod: s for s, (cod, _) in UNIDADES_EMP.items()}
    ano, mes = recorte["ano"], recorte["mes"]
    ultimo = (datetime(ano + (mes == 12), mes % 12 + 1, 1) - datetime(ano, mes, 1)).days
    corpo = {"operationName": "buscaEmpenhoCredor", "query": _Q_EMPENHOS, "variables": {"criterio": {
        "dataEmpenhoInicio": f"{ano}-{mes:02d}-01", "dataEmpenhoFim": f"{ano}-{mes:02d}-{ultimo:02d}",
        "administracao": adm}}}
    ctx = f"TJPA empenhos {ano}/{mes:02d}"

    def _consulta():
        with http_client.new_client(timeout=300) as c:
            h = {"Authorization": f"Bearer {_token_publico(c)}", "Content-Type": "application/json",
                 "Referer": f"{config.TJPA_PORTAL_BASE}/"}
            try:
                r = comum.requisicao(c, "POST", TJPA_EMP_API, json=corpo, headers=h, tentativas=1, contexto=ctx)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (401, 403):  # token publico trocado: pega outro
                    raise ErroTransitorio(f"{ctx}: token recusado (HTTP {exc.response.status_code})") from exc
                raise
            j = comum.json_de(r, ctx)
        if not isinstance(j, dict):
            raise RespostaInvalida(f"{ctx}: resposta GraphQL fora do formato")
        if j.get("errors"):
            raise PaginaDeErro(f"TJPA empenhos: {j['errors']}"[:500])
        dados = j.get("data")
        busca = dados.get("buscaEmpenhoCredor") if isinstance(dados, dict) else None
        if not isinstance(busca, dict):
            raise RespostaInvalida(f"{ctx}: resposta sem data.buscaEmpenhoCredor")
        res = busca.get("result")
        if res is not None and not isinstance(res, list):
            raise RespostaInvalida(f"{ctx}: 'result' nao e lista")
        return res or []

    # token + consulta juntos: um token vencido no meio vem de novo na proxima tentativa
    linhas = comum.tentar(_consulta, tentativas=3, espera=5, contexto=ctx)
    for e in linhas:
        adm_e = e.pop("administracao", None) or {}
        cred = e.pop("credor", None) or {}
        yield {"ug_sigla": sigla_de.get(adm_e.get("codigo"), adm_e.get("nome")),
               "unidade": adm_e.get("nome"),
               **{k: v for k, v in e.items() if k != "dataEmpenho"},
               "data_empenho": _data_js(e.get("dataEmpenho")),
               "credor_cpf_cnpj": cred.get("cpfCnpj"), "credor_nome": cred.get("nome"),
               "credor_inscricao": cred.get("inscricao")}
    log.info("TJPA empenhos %d/%02d: %d linhas", ano, mes, len(linhas))
