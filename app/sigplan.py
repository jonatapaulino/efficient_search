"""SIGPLAN — Transparencia Publica do planejamento do Executivo do Para.

https://www.sistemas.pa.gov.br/sigplan/transparencia/index-v2.php
Os relatorios saem de um POST em modulo-v2.php (sem login) e voltam como tabela
HTML (thead com rowspan/colspan + tbody). Um dataset por relatorio.

Abrangencia ESTADUAL (fAbrangencia=3, funcao TODAS) para os relatorios que a
aceitam. Os dois "Valores Previstos e Realizados por Programa" so aceitam
abrangencia regional e uma regiao por consulta: consultam-se as 12 regioes de
integracao e as linhas levam a coluna 'regiao' (a soma cobre o estado).

Periodo: por ano, desde 2018. O relatorio por PPA so tem PPA 2016-2019 e
2020-2023 no portal (snapshot com os dois)."""

import html
import logging
import re
import time
import unicodedata
from datetime import datetime
from typing import Iterator, Optional

from app import config, http_client

log = logging.getLogger(__name__)

SIGLA = "ESTADO-PA"
URL = f"{config.SIGPLAN_BASE.rstrip('/')}/sigplan/transparencia/modulo-v2.php"
REFERER = f"{config.SIGPLAN_BASE.rstrip('/')}/sigplan/transparencia/index-v2.php"
ANO_INICIAL = 2018

REGIOES = {
    "8": "Araguaia", "10": "Baixo Amazonas", "9": "Carajás", "2": "Guajará", "3": "Guamá",
    "7": "Lago de Tucuruí", "1": "Marajó", "4": "Rio Caeté", "6": "Rio Capim", "11": "Tapajós",
    "5": "Tocantins", "12": "Xingu",
}
PPAS = {"5": "PPA 2016-2019", "6": "PPA 2020-2023"}

# slug do dataset -> (codigo do relatorio no portal, tipo, rotulo no painel)
#   tipo 'estadual' = por ano, abrangencia estadual
#   tipo 'regional' = por ano, 12 regioes
#   tipo 'ppa'      = snapshot, 12 regioes x PPAs
RELATORIOS = {
    "sigplan_convenios_entidades": ("ConvenioRepassesEnt", "estadual",
                                    "Convênios e repasses com entidades"),
    "sigplan_convenios_prefeituras": ("ConvenioRepassesPref", "estadual",
                                      "Convênios e repasses com prefeituras"),
    "sigplan_convenios_pref_obras": ("ConvenioRepassesPrefObras", "estadual",
                                     "Convênios e repasses com prefeituras — obras"),
    "sigplan_convenios_pref_obras_sf": ("ConvenioRepassesPrefObrasSF", "estadual",
                                        "Convênios e repasses com prefeituras — obras (sem função)"),
    "sigplan_acoes": ("AcoesPrevRealEstado", "estadual", "Ações previstas e realizadas"),
    "sigplan_invest_obras": ("InvestimentosRealizadosModPublic", "estadual",
                             "Investimentos realizados — obras"),
    "sigplan_invest_obras_sf": ("InvestimentosRealizadosModPublicSF", "estadual",
                                "Investimentos realizados — obras (sem função)"),
    "sigplan_invest_equipamentos": ("InvestimentosEquipamentos", "estadual",
                                    "Investimentos realizados — equipamentos"),
    "sigplan_programas_ano": ("ValoresPrevistosAno", "regional",
                              "Valores previstos e realizados por programa — ano"),
    "sigplan_programas_ppa": ("ValoresPrevistosPPA", "ppa",
                              "Valores previstos e realizados por programa — PPA"),
}


def sigplan_orgaos(ano=None, mes=None) -> list[dict]:
    return [{"sigla": SIGLA, "orgao": "Governo do Estado do Pará (SIGPLAN, abrangência estadual)"}]


def anos_periods() -> list[dict]:
    return [{"ano": a, "mes": None} for a in range(ANO_INICIAL, datetime.now().year + 1)]


def _meu(siglas) -> bool:
    return not siglas or SIGLA in {str(s).upper() for s in siglas}


def _slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


def _texto(h: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h))).strip()


_RE_NUM = re.compile(r"^(?:R\$\s*)?-?[\d.]+,\d{2}$")


def _valor(v: str):
    """'R$ 1.234,56' / '1.234,56' -> 1234.56; o resto fica como texto."""
    if _RE_NUM.match(v):
        return float(v.replace("R$", "").strip().replace(".", "").replace(",", "."))
    return v if v != "" else None


_RE_TR = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_RE_CEL = re.compile(r"<t([hd])([^>]*)>(.*?)</t[hd]>", re.S)


def _cabecalho(thead: str) -> list[Optional[str]]:
    """Nomes das colunas a partir de um thead com rowspan/colspan. Colunas
    agrupadas viram 'grupo_sub' (ex.: execucao_por_ano_2025); '---' vira None."""
    grade: dict[tuple[int, int], str] = {}
    for i, tr in enumerate(_RE_TR.findall(thead)):
        col = 0
        for _, attrs, conteudo in _RE_CEL.findall(tr):
            while (i, col) in grade:
                col += 1
            rs = int((re.search(r'rowspan="(\d+)"', attrs) or [0, 1])[1])
            cs = int((re.search(r'colspan="(\d+)"', attrs) or [0, 1])[1])
            nome = _texto(conteudo)
            for r in range(rs):
                for c in range(cs):
                    anterior = grade.get((i + r, col + c))
                    grade[(i + r, col + c)] = nome if anterior is None else anterior
            col += cs
    if not grade:
        return []
    linhas = max(r for r, _ in grade) + 1
    colunas = max(c for _, c in grade) + 1
    nomes = []
    for c in range(colunas):
        partes = []
        for r in range(linhas):
            p = grade.get((r, c))
            if p and (not partes or partes[-1] != p):
                partes.append(p)
        if not partes or partes[-1].strip("- ") == "":
            nomes.append(None)
        else:
            nomes.append(_slug(" ".join(partes)) or None)
    return nomes


def _tabela(pagina: str) -> Iterator[dict]:
    pagina = re.sub(r"(?s)<!--.*?-->", "", pagina)
    i = pagina.find("<thead")
    j = pagina.find("</thead>", i)
    if i < 0 or j < 0:
        return
    nomes = _cabecalho(pagina[i:j])
    k = pagina.find("<tbody", j)
    fim = pagina.find("</tbody>", k)
    for m in _RE_TR.finditer(pagina, k, fim if fim > 0 else len(pagina)):
        cels = [_texto(c[2]) for c in _RE_CEL.findall(m.group(1))]
        if len(cels) != len(nomes):
            continue  # linhas de subtotal/agrupamento
        linha = {n: _valor(v) for n, v in zip(nomes, cels) if n}
        if any(v not in (None, "") for v in linha.values()):
            yield linha


def _consulta(client, dados: dict) -> str:
    erro = None
    for tentativa in range(3):
        try:
            r = client.post(URL, data=dados, headers={"Referer": REFERER})
            r.raise_for_status()
            return r.text
        except Exception as e:
            erro = e
            time.sleep(5 * (tentativa + 1))
    raise erro


def _iter(slug: str):
    codigo, tipo, _ = RELATORIOS[slug]

    def iter_rows(recorte: dict, siglas: Optional[list]) -> Iterator[dict]:
        if not _meu(siglas):
            return
        n = 0
        with http_client.new_client(timeout=600) as c:
            if tipo == "estadual":
                ano = str(recorte["ano"])
                pagina = _consulta(c, {"fRelatorio": codigo, "fAno[]": [ano], "fAnoUnico": ano,
                                       "fFunId[]": ["5555"], "fAbrangencia": "3"})
                for linha in _tabela(pagina):
                    n += 1
                    yield {"ano_consulta": int(ano), **linha}
            else:
                consultas = ([{"fAnoUnico": str(recorte["ano"]), "fAno[]": [str(recorte["ano"])]}]
                             if tipo == "regional" else [{"fPpa": p} for p in PPAS])
                for extra in consultas:
                    for reg, nome in REGIOES.items():
                        pagina = _consulta(c, {"fRelatorio": codigo, "fAbrangencia": "1",
                                               "fAbrangenciaReg": "1", "fRegiaoUnico": reg,
                                               "fFunId[]": ["5555"], **extra})
                        for linha in _tabela(pagina):
                            n += 1
                            ctx = ({"ppa": PPAS[extra["fPpa"]]} if "fPpa" in extra
                                   else {"ano_consulta": int(recorte["ano"])})
                            yield {"regiao": nome, **ctx, **linha}
        log.info("SIGPLAN %s %s: %d linhas", slug, recorte.get("ano", "-"), n)

    return iter_rows


ITERS = {slug: _iter(slug) for slug in RELATORIOS}
