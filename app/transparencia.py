"""Registro de datasets de dados abertos do Portal da Transparencia.

Cada dataset expõe a mesma interface:
  list_periods() -> [{'ano','mes'?}] crescente (vazio para snapshot)
  list_orgaos(ano, mes) -> [{'sigla','orgao'}]  (sigla ou nome — rotulo de filtro)
  iter_rows(recorte, siglas|None) -> linhas do recorte

granularity:
  'mes'      — um documento por (ano, mes)
  'ano'      — um documento por ano
  'range'    — um documento unico cobrindo o intervalo pedido
  'snapshot' — um documento unico, sem periodo

recorte carregado ate o fetch: {"ano","mes"} | {"ano"} |
{"ano_ini","mes_ini","ano_fim","mes_fim"} | {}.
Sigla (ou nome, conforme o dataset) e a chave estavel de filtro de orgao —
ids mudam por competencia e por API."""

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterator, Optional

from celery.exceptions import SoftTimeLimitExceeded

from app import alepa, datasets, despesas, dpepa, folha, mppa, sigplan, tcm, tjpa
from app.coletores_comum import chave_mes

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DatasetSpec:
    slug: str
    granularity: str  # 'mes' | 'ano' | 'range' | 'snapshot'
    list_periods: Callable[[], list[dict]]
    list_orgaos: Callable[[int, int], list[dict]]
    iter_rows: Callable[[dict, Optional[list[str]]], Iterator[dict]]
    # datasets que tambem publicam documentos PDF por orgao
    iter_docs: Optional[Callable[[dict, Optional[list[str]]], Iterator[dict]]] = None
    # False = fora de "todos os datasets" (volume grande / fonte nao financeira)
    incluir_em_todos: bool = True


def _mes_iters(iter_ano_mes):
    """Adapta iter(ano, mes, siglas) para iter_rows(recorte, siglas)."""
    return lambda recorte, siglas: iter_ano_mes(recorte["ano"], recorte["mes"], siglas)


DATASETS: dict[str, DatasetSpec] = {
    "folha": DatasetSpec("folha", "mes", folha.list_periods, folha.list_orgaos,
                         _mes_iters(folha.iter_rows)),
    "despesas": DatasetSpec("despesas", "mes", despesas.list_periods, despesas.list_orgaos_mes,
                            _mes_iters(despesas.iter_rows)),
    "empenhos": DatasetSpec("empenhos", "mes", datasets.empenhos_periods, datasets.empenhos_orgaos,
                            datasets.empenhos_iter),
    "transf_recursos": DatasetSpec("transf_recursos", "mes", datasets.transf_rec_periods,
                                   datasets.transf_rec_orgaos, datasets.transf_rec_iter),
    "receitas": DatasetSpec("receitas", "mes", datasets.receitas_periods, datasets.receitas_orgaos,
                            datasets.receitas_iter),
    "bens_moveis": DatasetSpec("bens_moveis", "mes", datasets.bens_moveis_periods,
                               datasets.bens_moveis_orgaos, datasets.bens_moveis_iter),
    "diarias": DatasetSpec("diarias", "range", datasets.diarias_periods, datasets.diarias_orgaos,
                           datasets.diarias_iter),
    "suprimento": DatasetSpec("suprimento", "ano", datasets.suprimento_periods,
                              datasets.suprimento_orgaos, datasets.suprimento_iter),
    "obras": DatasetSpec("obras", "ano", datasets.obras_periods, datasets.obras_orgaos,
                         datasets.obras_iter),
    "areas": DatasetSpec("areas", "ano", datasets.areas_periods, datasets.areas_orgaos,
                         datasets.areas_iter),
    "bens_imoveis": DatasetSpec("bens_imoveis", "snapshot", lambda: [],
                                datasets.bens_imoveis_orgaos, datasets.bens_imoveis_iter),
    "transf_voluntarias": DatasetSpec("transf_voluntarias", "snapshot", lambda: [],
                                      datasets.transf_vol_orgaos, datasets.transf_vol_iter,
                                      datasets.transf_vol_docs),
    "licitacoes": DatasetSpec("licitacoes", "snapshot", lambda: [],
                              datasets.transf_vol_orgaos,
                              datasets.transf_vol_licitacoes),
    "pncp_contratos": DatasetSpec("pncp_contratos", "ano", datasets.pncp_periods,
                                  datasets.pncp_orgaos, datasets.pncp_contratos_iter,
                                  datasets.pncp_contratos_docs),
    "empenhos_ug": DatasetSpec("empenhos_ug", "mes", datasets.empenhos_periods,
                               datasets.empenhos_ug_orgaos, datasets.empenhos_ug_iter,
                               incluir_em_todos=False),
    "despesas_ug": DatasetSpec("despesas_ug", "mes", despesas.list_periods,
                               datasets.despesas_ug_orgaos, datasets.despesas_ug_iter,
                               incluir_em_todos=False),
    "tjpa_folha": DatasetSpec("tjpa_folha", "mes", tjpa.tjpa_periods, tjpa.tjpa_orgaos,
                              tjpa.tjpa_folha_iter, incluir_em_todos=False),
    "tjpa_licitacoes": DatasetSpec("tjpa_licitacoes", "ano", tjpa.tjpa_lic_periods, tjpa.tjpa_orgaos,
                                   tjpa.tjpa_lic_iter, incluir_em_todos=False),
    "tjpa_empenhos": DatasetSpec("tjpa_empenhos", "mes", tjpa.tjpa_emp_periods, tjpa.tjpa_emp_orgaos,
                                 tjpa.tjpa_emp_iter, incluir_em_todos=False),
    "dpepa_folha": DatasetSpec("dpepa_folha", "mes", dpepa.folha_periods, dpepa.dpepa_orgaos,
                               dpepa.folha_iter, incluir_em_todos=False),
    "dpepa_despesas": DatasetSpec("dpepa_despesas", "mes", dpepa.despesas_periods, dpepa.dpepa_orgaos,
                                  dpepa.despesas_iter, incluir_em_todos=False),
    "dpepa_receitas": DatasetSpec("dpepa_receitas", "ano", dpepa.receitas_periods, dpepa.dpepa_orgaos,
                                  dpepa.receitas_iter, incluir_em_todos=False),
    "dpepa_licitacoes": DatasetSpec("dpepa_licitacoes", "snapshot", lambda: [], dpepa.dpepa_orgaos,
                                    dpepa.licitacoes_iter, incluir_em_todos=False),
    "dpepa_convenios": DatasetSpec("dpepa_convenios", "snapshot", lambda: [], dpepa.dpepa_orgaos,
                                   dpepa.convenios_iter, incluir_em_todos=False),
    "dpepa_contratos": DatasetSpec("dpepa_contratos", "snapshot", lambda: [], dpepa.dpepa_orgaos,
                                   dpepa.contratos_iter, incluir_em_todos=False),
    "alepa_receitas": DatasetSpec("alepa_receitas", "ano", alepa.receitas_periods, alepa.alepa_orgaos,
                                  alepa.receitas_iter, incluir_em_todos=False),
    "alepa_diarias": DatasetSpec("alepa_diarias", "snapshot", lambda: [], alepa.alepa_orgaos,
                                 alepa.ITERS["alepa_diarias"], incluir_em_todos=False),
    "alepa_quadro_pessoal": DatasetSpec("alepa_quadro_pessoal", "snapshot", lambda: [], alepa.alepa_orgaos,
                                        alepa.quadro_pessoal_iter, incluir_em_todos=False),
    "alepa_estagiarios": DatasetSpec("alepa_estagiarios", "snapshot", lambda: [], alepa.alepa_orgaos,
                                     alepa.estagiarios_iter, incluir_em_todos=False),
    "alepa_folha": DatasetSpec("alepa_folha", "mes", alepa.folha_periods, alepa.alepa_orgaos,
                               alepa.folha_iter, incluir_em_todos=False),
    "alepa_despesas": DatasetSpec("alepa_despesas", "snapshot", lambda: [], alepa.alepa_orgaos,
                                    alepa.ITERS["alepa_despesas"], incluir_em_todos=False),
    "alepa_pagamentos": DatasetSpec("alepa_pagamentos", "snapshot", lambda: [], alepa.alepa_orgaos,
                                      alepa.ITERS["alepa_pagamentos"], incluir_em_todos=False),
    "alepa_verba_indenizatoria": DatasetSpec("alepa_verba_indenizatoria", "snapshot", lambda: [], alepa.alepa_orgaos,
                                               alepa.ITERS["alepa_verba_indenizatoria"], incluir_em_todos=False),
    "alepa_diarias_deputados": DatasetSpec("alepa_diarias_deputados", "snapshot", lambda: [], alepa.alepa_orgaos,
                                             alepa.ITERS["alepa_diarias_deputados"], incluir_em_todos=False),
    "alepa_contratos": DatasetSpec("alepa_contratos", "snapshot", lambda: [], alepa.alepa_orgaos,
                                     alepa.ITERS["alepa_contratos"], incluir_em_todos=False),
    "alepa_licitacoes": DatasetSpec("alepa_licitacoes", "snapshot", lambda: [], alepa.alepa_orgaos,
                                      alepa.ITERS["alepa_licitacoes"], incluir_em_todos=False),
    "alepa_terceirizados": DatasetSpec("alepa_terceirizados", "snapshot", lambda: [], alepa.alepa_orgaos,
                                         alepa.ITERS["alepa_terceirizados"], incluir_em_todos=False),
    "alepa_obras": DatasetSpec("alepa_obras", "snapshot", lambda: [], alepa.alepa_orgaos,
                                 alepa.ITERS["alepa_obras"], incluir_em_todos=False),
    "tcm_folha": DatasetSpec("tcm_folha", "mes", tcm.folha_periods, tcm.tcm_orgaos,
                             tcm.folha_iter, incluir_em_todos=False),
    "tcm_empenhos": DatasetSpec("tcm_empenhos", "snapshot", lambda: [], tcm.tcm_orgaos,
                                tcm.empenhos_iter, incluir_em_todos=False),
    "tcm_despesas": DatasetSpec("tcm_despesas", "ano", tcm.despesas_periods, tcm.tcm_orgaos,
                                tcm.despesas_iter, incluir_em_todos=False),
    "tcm_diarias": DatasetSpec("tcm_diarias", "snapshot", lambda: [], tcm.tcm_orgaos,
                               tcm.diarias_iter, incluir_em_todos=False),
    "tcm_pagamentos": DatasetSpec("tcm_pagamentos", "snapshot", lambda: [], tcm.tcm_orgaos,
                                  tcm.pagamentos_iter, incluir_em_todos=False),
    "tcm_receitas": DatasetSpec("tcm_receitas", "ano", tcm.receitas_periods, tcm.tcm_orgaos,
                                tcm.receitas_iter, incluir_em_todos=False),
    "mppa_folha": DatasetSpec("mppa_folha", "mes", mppa.folha_periods, mppa.mppa_orgaos,
                                mppa.folha_iter, incluir_em_todos=False),
    "mppa_empenhos": DatasetSpec("mppa_empenhos", "ano", mppa.anos_periods, mppa.mppa_orgaos,
                                   mppa.empenhos_iter, incluir_em_todos=False),
    "mppa_pagamentos": DatasetSpec("mppa_pagamentos", "ano", mppa.anos_periods, mppa.mppa_orgaos,
                                     mppa.pagamentos_iter, incluir_em_todos=False),
    "mppa_diarias": DatasetSpec("mppa_diarias", "ano", mppa.anos_periods, mppa.mppa_orgaos,
                                  mppa.diarias_iter, incluir_em_todos=False),
    "mppa_despesas": DatasetSpec("mppa_despesas", "ano", mppa.anos_periods, mppa.mppa_orgaos,
                                   mppa.despesas_iter, incluir_em_todos=False),
    "mppa_receitas": DatasetSpec("mppa_receitas", "ano", mppa.anos_periods, mppa.mppa_orgaos,
                                   mppa.receitas_iter, incluir_em_todos=False),
    "sigplan_convenios_entidades": DatasetSpec("sigplan_convenios_entidades", "ano", sigplan.anos_periods, sigplan.sigplan_orgaos,
                                                 sigplan.ITERS["sigplan_convenios_entidades"], incluir_em_todos=False),
    "sigplan_convenios_prefeituras": DatasetSpec("sigplan_convenios_prefeituras", "ano", sigplan.anos_periods, sigplan.sigplan_orgaos,
                                                   sigplan.ITERS["sigplan_convenios_prefeituras"], incluir_em_todos=False),
    "sigplan_convenios_pref_obras": DatasetSpec("sigplan_convenios_pref_obras", "ano", sigplan.anos_periods, sigplan.sigplan_orgaos,
                                                  sigplan.ITERS["sigplan_convenios_pref_obras"], incluir_em_todos=False),
    "sigplan_convenios_pref_obras_sf": DatasetSpec("sigplan_convenios_pref_obras_sf", "ano", sigplan.anos_periods, sigplan.sigplan_orgaos,
                                                     sigplan.ITERS["sigplan_convenios_pref_obras_sf"], incluir_em_todos=False),
    "sigplan_acoes": DatasetSpec("sigplan_acoes", "ano", sigplan.anos_periods, sigplan.sigplan_orgaos,
                                   sigplan.ITERS["sigplan_acoes"], incluir_em_todos=False),
    "sigplan_invest_obras": DatasetSpec("sigplan_invest_obras", "ano", sigplan.anos_periods, sigplan.sigplan_orgaos,
                                          sigplan.ITERS["sigplan_invest_obras"], incluir_em_todos=False),
    "sigplan_invest_obras_sf": DatasetSpec("sigplan_invest_obras_sf", "ano", sigplan.anos_periods, sigplan.sigplan_orgaos,
                                             sigplan.ITERS["sigplan_invest_obras_sf"], incluir_em_todos=False),
    "sigplan_invest_equipamentos": DatasetSpec("sigplan_invest_equipamentos", "ano", sigplan.anos_periods, sigplan.sigplan_orgaos,
                                                 sigplan.ITERS["sigplan_invest_equipamentos"], incluir_em_todos=False),
    "sigplan_programas_ano": DatasetSpec("sigplan_programas_ano", "ano", sigplan.anos_periods, sigplan.sigplan_orgaos,
                                           sigplan.ITERS["sigplan_programas_ano"], incluir_em_todos=False),
    "sigplan_programas_ppa": DatasetSpec("sigplan_programas_ppa", "snapshot", lambda: [], sigplan.sigplan_orgaos,
                                           sigplan.ITERS["sigplan_programas_ppa"], incluir_em_todos=False),
    "diario_oficial": DatasetSpec("diario_oficial", "ano", datasets.diario_periods,
                                  datasets.diario_orgaos, datasets.diario_iter,
                                  datasets.diario_docs, incluir_em_todos=False),
}


def get_spec(dataset: str) -> DatasetSpec | None:
    return DATASETS.get(dataset)


def build_recortes(spec: DatasetSpec, ini, fim) -> list[dict]:
    """Unidades de coleta do job conforme a granularidade."""
    if spec.granularity == "snapshot":
        return [{}]
    if spec.granularity == "range":
        return [{
            "ano_ini": ini[0], "mes_ini": ini[1],
            "ano_fim": fim[0], "mes_fim": fim[1],
        }]
    periodos = spec.list_periods()
    if spec.granularity == "ano":
        return [
            {"ano": p["ano"]} for p in periodos
            if ini[0] <= p["ano"] <= fim[0]
        ]
    # mes 13 (13o salario, ex.: ALEPA) conta como dezembro: antes (2025, 13)
    # ficava fora de jan..dez/2025 e o 13o nunca era coletado
    return [
        {"ano": p["ano"], "mes": p["mes"]} for p in periodos
        if tuple(ini) <= chave_mes(p["ano"], p["mes"]) <= tuple(fim)
    ]


def synthetic_url(dataset: str, recorte: dict, orgao: Optional[str]) -> str:
    """Chave de dedup do documento gerado (dataset + recorte + orgao).
    orgao=None => unico arquivo do recorte (dataset sem orgaos / varredura
    unica); senao, um documento por orgao."""
    if "mes" in recorte:
        chave = f"{recorte['ano']}/{recorte['mes']:02d}"
    elif "ano" in recorte:
        chave = str(recorte["ano"])
    elif "ano_ini" in recorte:
        chave = (
            f"{recorte['ano_ini']}-{recorte['mes_ini']:02d}"
            f"_{recorte['ano_fim']}-{recorte['mes_fim']:02d}"
        )
    else:
        chave = "snapshot"
    sufixo = f"/{orgao}" if orgao else ""
    return f"transparencia://{dataset}/{chave}{sufixo}"


def _norm(txt: str) -> str:
    """Normaliza para comparacao de nomes entre APIs (sem acento/case/espaco)."""
    import unicodedata

    return re.sub(
        r"\s+", " ",
        "".join(
            c for c in unicodedata.normalize("NFKD", str(txt).upper())
            if not unicodedata.combining(c)
        ),
    ).strip()


def nomes_oficiais() -> list[tuple[str, str]]:
    """[(nome oficial, sigla)] da lista de orgaos das despesas/empenhos — o
    campo 'orgao' vem como 'NOME OFICIAL-SIGLA' e e o unico que expoe o par
    (nome oficial + sigla) igual ao dos outros datasets. Vazio se a API caiu
    (ou respondeu fora do formato)."""
    from app import coletores_comum as comum
    from app import config, http_client

    for base in (
        f"{config.DESPESAS_API_BASE}/orgaos/atualizado",
        f"{config.EMPENHOS_API_BASE}/filtros/orgaos-empenho",
    ):
        try:
            with http_client.new_client(timeout=20) as c:
                resp = comum.requisicao(c, "GET", base, params={"ano": datetime.now().year},
                                        tentativas=1, contexto=base)
                rows = comum.lista_json(comum.json_de(resp, base), "data", base)
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            log.info("Lista de orgaos indisponivel em %s: %s", base, exc)
            continue
        out = []
        for g in rows:
            sigla = g.get("sigla") if isinstance(g, dict) else None
            if not sigla:
                continue
            nome = g.get("orgao") or ""
            if "-" in nome:
                nome = nome.rsplit("-", 1)[0]  # 'NOME OFICIAL-SIGLA' -> nome
            out.append((nome.strip(), sigla))
        if out:
            return out
    return []


def _build_sigla_canon() -> dict:
    out = {}
    for nome, sigla in nomes_oficiais():
        out.setdefault(_chave(sigla), sigla)
        if nome:
            out.setdefault(_chave(nome), sigla)
    return out


def _chave(txt: str) -> str:
    """Chave de comparacao: sem acento, maiuscula, so letras e numeros —
    'IDEFLOR-BIO', 'IDEFLORBIO' e 'Ideflor - Bio' viram a mesma chave."""
    return re.sub(r"[^A-Z0-9]", "", _norm(txt))


def _nome_seguro(txt: str) -> str:
    """Nome de pasta: sem acento (antes 'AGÊNCIA' virava 'AG_NCIA'), sem
    pontos/espacos ('FUND. SANTA CASA' -> 'FUND_SANTA_CASA')."""
    s = re.sub(r"[^A-Z0-9-]+", "_", _norm(txt))
    s = re.sub(r"_*-_*", "-", s)  # 'IDEFLOR - BIO' -> 'IDEFLOR-BIO', nao 'IDEFLOR_-_BIO'
    return re.sub(r"_+", "_", s).strip("_-")[:50] or "SEM_NOME"


# API de orgaos fora do ar: o mapa vazio vale so por este tempo (cache
# negativo). Sem ele, CADA orgao_slug() refazia 2 pedidos (ate 20 s cada) — o
# plano de "todos os datasets" chama orgao_slug dezenas de vezes num so pedido.
CANON_FALHA_TTL = 60
_canon_falhou_em: Optional[float] = None
_canon_lock = threading.Lock()


def _sigla_canon() -> dict:
    """Mapa cacheado por processo de nome-oficial/sigla -> sigla canonica.
    Mapa vazio (API fora do ar) NAO fica no cache de 5 min: antes ele valia
    por 5 min e os arquivos desse intervalo iam para pastas com o nome por
    extenso. Fica so no cache negativo de CANON_FALHA_TTL s (nova tentativa
    depois disso)."""
    global _canon_falhou_em
    with _canon_lock:
        if _canon_falhou_em is not None and time.monotonic() - _canon_falhou_em < CANON_FALHA_TTL:
            return {}
    mapa = folha._cached("canon:siglas", _build_sigla_canon)
    with _canon_lock:
        if not mapa:
            folha._descarta("canon:siglas")
            _canon_falhou_em = time.monotonic()
        else:
            _canon_falhou_em = None
    return mapa


# Mesmo orgao com rotulos diferentes em APIs diferentes (sigla de um lado, nome
# por extenso ou outra sigla do outro). Destino = sigla oficial da API de
# despesas (a lista base do painel). So equivalencias inequivocas — rotulos
# ambiguos (ex.: 'Gabinete do Governador', SEJUDH x SEJU x SEIRDH, que sao
# secretarias de epocas diferentes) ficam de fora de proposito.
# Para acrescentar: 'rotulo como vem na API': 'SIGLA OFICIAL'.
APELIDOS = {
    "AGÊNCIA ESTADUAL DE REGULAÇÃO E CONTROLE DE SERVIÇOS PÚBLICOS DO ESTADO DO PARÁ": "ARCON",
    "CASA CIVIL": "GAB. GOV - CASA CIV",
    "CASA CIVIL DA GOVERNADORIA": "GAB. GOV - CASA CIV",
    "GABGOV (CASA CIVIL)": "GAB. GOV - CASA CIV",
    "CASA MILIT": "CASA MILITAR",
    "GABGOV (CASA MILITAR)": "CASA MILITAR",
    "GAB/VICE": "GAB. VICE-GOVERNADO",
    "GABINETE DO VICE-GOVERNADOR": "GAB. VICE-GOVERNADO",
    "DEFENSORIA PÚBLICA DO ESTADO DO PARÁ": "DEFPUB",
    "EMP.TEC.DA INFORMACAO E COMUNICACAO DO ESTADO DO PARA.": "PRODEPA",
    "EMPRESA ASSISTÊNCIA TÉCNICA E EXTENSÃO RURAL DO ESTADO DO PARÁ": "EMATER",
    "FSCMP": "FUND. SANTA CASA",
    "FSCMPA": "FUND. SANTA CASA",
    "INSTITUTO DE DESENVOLVIMENTO FLORESTAL E DA BIODIVERSIDADE DO ESTADO DO PARÁ": "IDEFLOR-BIO",
    "INSTITUTO_DE_DESENVOLVIMENTO_FLORESTAL_E_DA_BIODIV": "IDEFLOR-BIO",
    "NÚCLEO DE GERENCIAMENTO DE TRANSPORTE METROPOLITANO": "NGTM",
    "NÚCLEO DE GERENCIAMENTO DO PROGRAMA DE MICROCRÉDITO": "NGPMCREDCID",
    "NGPM": "NGPMCREDCID",
    "CREDCIDADÃO": "NGPMCREDCID",
    "PARATUR - ÓRGÃO EM EXTINÇÃO": "PARATUR-EXT",
    "PC": "POLICIA CIVIL",
    "PCPA": "POLICIA CIVIL",
    "POLÍCIA CIENTÍFICA DO PARÁ": "PCEPA",
    "POLÍCIA MILITAR DO ESTADO DO PARÁ": "PMPA",
    "SECRETARIA DE ESTADO DE DESENVOLVIMENTO URBANO E OBRAS PÚBLICAS": "SEDOP",
    "SECRETARIA DE ESTADO DE SEGURANÇA PÚBLICA": "SEGUP",
    "SECRETARIA DE ESTADO DE AGRICULTURA FAMILIAR": "SEAF",
    "TRIBUNAL DE CONTAS DO ESTADO": "TCE",
    "TRIBUNAL DE JUSTIÇA DO ESTADO": "TJPA",
    "TRIBUNAL_DE_JUSTI_A_DO_ESTADO": "TJPA",  # nome com acento ja quebrado (versao antiga)
}


def _apelidos() -> dict:
    return {_chave(k): v for k, v in APELIDOS.items()}


_APELIDOS_CHAVE = None


def orgao_slug(label: str, canon: Optional[dict] = None) -> str:
    """Nome de diretorio do orgao: sigla canonica quando conhecida
    (ex.: 'Secretaria de Estado de Saúde Pública' -> 'SESPA'); senao,
    nome seguro do proprio rotulo. Sempre passa por _nome_seguro — a sigla
    da API tambem vem com espacos/pontos ('GAB. GOV - CASA CIV').
    canon: mapa de _sigla_canon() ja obtido (quem chama muitas vezes seguidas
    pega o mapa uma vez so)."""
    global _APELIDOS_CHAVE
    if _APELIDOS_CHAVE is None:
        _APELIDOS_CHAVE = _apelidos()
    chave = _chave(label)
    alvo = _APELIDOS_CHAVE.get(chave)
    if alvo:
        chave = _chave(alvo)
    sigla = (_sigla_canon() if canon is None else canon).get(chave) or alvo
    return _nome_seguro(sigla or str(label))


def recorte_label(recorte: dict) -> str:
    """Rotulo do recorte para o nome do arquivo."""
    if "mes" in recorte:
        return f"{recorte['ano']}-{recorte['mes']:02d}"
    if "ano" in recorte:
        return str(recorte["ano"])
    if "ano_ini" in recorte:
        return (
            f"{recorte['ano_ini']}-{recorte['mes_ini']:02d}"
            f"_a_{recorte['ano_fim']}-{recorte['mes_fim']:02d}"
        )
    return "snapshot"


# ---------------- "todos os datasets" com os orgaos dos outros poderes ----------------
# Datasets de portais proprios (TJPA, DPE, ALEPA, TCM, MPPA, SIGPLAN) tem a lista de
# orgaos/unidades fixa no proprio modulo. Em "todos os datasets" eles entram junto com
# os do Executivo, e a selecao de orgaos vai para o dataset certo: marcar so ALEPA nao
# poe os datasets do Executivo na fila (e vice-versa).
PREFIXOS_PROPRIOS = ("tjpa_", "dpepa_", "alepa_", "tcm_", "mppa_", "sigplan_")


# Fundos e encargos da LOA que o portal publica como UNIDADES GESTORAS (UG) dentro de
# um orgao maior. Aparecem na lista de orgaos de "todos os datasets" e vao para os
# datasets por UG (empenhos_ug, despesas_ug) — SEM sair dos datasets do Executivo:
# CGE e Casa Militar tambem sao orgaos la (folha etc.), por isso o rotulo exibido
# difere do rotulo real da UG ('ug'). sigla = o que o painel mostra e envia.
DATASETS_UG = ("empenhos_ug", "despesas_ug")
FUNDOS_UG = [
    {"sigla": "FINANPREV", "ug": "FINANPREV", "orgao": "Fundo Financeiro de Previdência (IGEPPS)"},
    {"sigla": "FUNPREV", "ug": "FUNPREV", "orgao": "Fundo Previdenciário (IGEPPS)"},
    {"sigla": "SPSM/PA", "ug": "SPSM/PA", "orgao": "Sistema de Proteção Social dos Militares (IGEPPS)"},
    {"sigla": "Enc. SEFA", "ug": "Enc. SEFA", "orgao": "Encargos Gerais sob a supervisão da SEFA"},
    {"sigla": "Enc. SEPLAD-AD", "ug": "Enc. SEPLAD-AD", "orgao": "Encargos Gerais sob a supervisão da SEPLAD — Administração"},
    {"sigla": "Enc. PGE", "ug": "Enc. PGE", "orgao": "Encargos Gerais sob a supervisão da PGE"},
    {"sigla": "Enc. CBM", "ug": "Enc. CBM", "orgao": "Encargos Gerais sob a supervisão do Corpo de Bombeiros"},
    {"sigla": "SEMAS-FEMA", "ug": "SEMAS-FEMA", "orgao": "Fundo Estadual de Meio Ambiente (SEMAS)"},
    {"sigla": "FESPDS", "ug": "FESPDS", "orgao": "Fundo Estadual de Segurança Pública e Defesa Social (SEGUP)"},
    {"sigla": "FCA", "ug": "FCA", "orgao": "Fundo de Compensação Ambiental (IDEFLOR-BIO)"},
    {"sigla": "SIT/RMB", "ug": "SIT/RMB", "orgao": "Fundo Estratégico do Sistema Integrado de Transporte da RMB (SEINFRA)"},
    {"sigla": "FEBOM", "ug": "FEBOM", "orgao": "Fundo Especial de Bombeiros (CBM)"},
    {"sigla": "FET/PA", "ug": "FET/PA", "orgao": "Fundo Estadual do Trabalho (SEASTER)"},
    {"sigla": "FEDDD", "ug": "FEDDD", "orgao": "Fundo Estadual de Defesa dos Direitos Difusos (SEJU)"},
    {"sigla": "FUNTRAD", "ug": "FUNTRAD", "orgao": "Fundo de Promoção do Trabalho Digno e Erradicação do Trabalho Escravo (SEIRDH)"},
    {"sigla": "Casa Militar (unid. gestora)", "ug": "Casa Militar", "orgao": "Casa Militar — empenhos e despesas pela unidade gestora"},
    {"sigla": "CGE (unid. gestora)", "ug": "CGE", "orgao": "Controladoria-Geral do Estado — empenhos e despesas pela unidade gestora"},
]


def _fundos_por_slug(canon: Optional[dict] = None) -> dict:
    """slug do rotulo exibido -> rotulo real da UG."""
    canon = _sigla_canon() if canon is None else canon
    return {orgao_slug(f["sigla"], canon): f["ug"] for f in FUNDOS_UG}


def orgaos_proprios(slug: str) -> Optional[list[dict]]:
    """Orgaos fixos de um dataset de portal proprio; None para os do Executivo."""
    if not slug.startswith(PREFIXOS_PROPRIOS):
        return None
    spec = DATASETS[slug]
    return spec.list_orgaos(0, 0)


def orgaos_extras() -> list[dict]:
    """Uniao (sem repeticao) dos orgaos dos portais proprios, para o painel."""
    canon = _sigla_canon()  # uma vez so por chamada
    vistos, out = set(), []
    for slug in DATASETS:
        for o in orgaos_proprios(slug) or []:
            chave = orgao_slug(o["sigla"], canon)
            if chave not in vistos:
                vistos.add(chave)
                out.append({"sigla": o["sigla"], "orgao": o["orgao"]})
    for fu in FUNDOS_UG:
        chave = orgao_slug(fu["sigla"], canon)
        if chave not in vistos:
            vistos.add(chave)
            out.append({"sigla": fu["sigla"], "orgao": fu["orgao"]})
    return out


def plano_todos(orgaos: Optional[list[str]]) -> list[tuple[str, Optional[list[str]]]]:
    """(dataset, orgaos) de 'todos os datasets'. orgaos None = todos os orgaos.
    O mapa de siglas e obtido UMA vez por chamada (antes, com a API de orgaos
    fora do ar, cada um dos muitos orgao_slug refazia 2 pedidos de ate 20 s)."""
    canon = _sigla_canon()
    slugs: dict[str, str] = {}

    def _slug(rotulo: str) -> str:
        if rotulo not in slugs:
            slugs[rotulo] = orgao_slug(rotulo, canon)
        return slugs[rotulo]

    proprios = {}
    for s in DATASETS:
        lista = orgaos_proprios(s)
        if lista is not None:
            proprios[s] = {_slug(o["sigla"]) for o in lista}
    todas_proprias = set().union(*proprios.values()) if proprios else set()
    fundos = _fundos_por_slug(canon)  # fundos/encargos: so existem nos datasets por UG
    plano = []
    for slug, spec in DATASETS.items():
        if slug in proprios:
            if orgaos is None:
                plano.append((slug, None))
            else:
                sel = [o for o in orgaos if _slug(o) in proprios[slug]]
                if sel:
                    plano.append((slug, sel))
        elif spec.incluir_em_todos:
            if orgaos is None:
                plano.append((slug, None))
            else:
                sel = [o for o in orgaos if _slug(o) not in todas_proprias and _slug(o) not in fundos]
                if sel:
                    plano.append((slug, sel))
    # fundos/encargos (UG): aditivo — nao tira nada dos datasets do Executivo
    sel_ug = (
        [f["ug"] for f in FUNDOS_UG] if orgaos is None
        else [fundos[_slug(o)] for o in orgaos if _slug(o) in fundos]
    )
    if sel_ug:
        plano += [(slug, sel_ug) for slug in DATASETS_UG]
    return plano
