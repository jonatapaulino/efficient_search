"""Robustez dos coletores: erro ou resposta fora do formato NUNCA vira 'zero
linhas', 'fim da paginacao' ou 'sem dados'. Sem rede: todo pedido HTTP passa
por um transporte falso (httpx.MockTransport)."""
import json
import time

import httpx
from celery.exceptions import SoftTimeLimitExceeded

from app import alepa, config, datasets, despesas, folha, http_client, mppa, sigplan, spa_js, tcm, tjpa, transparencia
from app import coletores_comum as comum
from app.erros import ErroTransitorio, PaginaDeErro, RespostaInvalida

comum._dormir = lambda s: None  # sem esperas entre tentativas
config.FOLHA_PAGE_DELAY_SECONDS = 0
tcm._PAUSA_PROGRESSO = 0

falhas = 0
PEDIDOS: list = []


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


def erro_de(fn):
    """Excecao levantada por fn() (None se nao levantou)."""
    try:
        fn()
    except Exception as e:  # o teste quer o tipo do erro
        return e
    return None


def js(corpo, status=200):
    return httpx.Response(status, content=json.dumps(corpo).encode(), headers={"content-type": "application/json"})


def cliente(handler):
    def h(req):
        PEDIDOS.append(req)
        return handler(req)
    return httpx.Client(transport=httpx.MockTransport(h), follow_redirects=True)


def rotas(handler):
    """Troca http_client.new_client por um cliente com o transporte falso."""
    http_client.new_client = lambda **kw: cliente(handler)


def limpa():
    folha._cache.clear()
    PEDIDOS.clear()


def em_ordem(*respostas):
    """Handler que devolve as respostas em ordem (a ultima se repete)."""
    fila = list(respostas)

    def h(req):
        r = fila.pop(0) if len(fila) > 1 else fila[0]
        if isinstance(r, Exception):
            raise r
        return r
    return h


# ===================================================== coletores_comum: pedido
limpa()
c = cliente(em_ordem(httpx.Response(503), httpx.Response(503), js({"ok": 1})))
r = comum.requisicao(c, "GET", "https://api.teste/x")
check(r.status_code == 200 and len(PEDIDOS) == 3, "requisicao: 503, 503, 200 -> tenta de novo e devolve o 200")

limpa()
e = erro_de(lambda: comum.requisicao(cliente(em_ordem(httpx.Response(429))), "GET", "https://api.teste/x"))
check(isinstance(e, ErroTransitorio) and "HTTP 429" in str(e) and len(PEDIDOS) == 3,
      f"requisicao: 429 de corpo vazio em todas -> ErroTransitorio (nunca 'sem dados'): {e!r}")

limpa()
e = erro_de(lambda: comum.requisicao(cliente(em_ordem(httpx.Response(404))), "GET", "https://api.teste/x"))
check(isinstance(e, httpx.HTTPStatusError) and len(PEDIDOS) == 1, "requisicao: 404 sobe na hora, sem nova tentativa")

limpa()
e = erro_de(lambda: comum.requisicao(cliente(em_ordem(httpx.ConnectError("recusada"))), "GET", "https://api.teste/x"))
check(isinstance(e, ErroTransitorio) and isinstance(e.__cause__, httpx.ConnectError) and len(PEDIDOS) == 3,
      f"requisicao: conexao recusada em todas -> ErroTransitorio com a causa encadeada: {e!r}")

limpa()
r = comum.requisicao(cliente(em_ordem(httpx.Response(204))), "GET", "https://api.teste/x")
check(r.status_code == 204, "requisicao: 204 e resposta valida (a fonte diz que nao ha nada)")

check(comum._espera(0, 2, httpx.Response(429, headers={"retry-after": "7"})) == 7, "requisicao: respeita Retry-After do 429")

# ======================================================= JSON / envelopes
e = erro_de(lambda: comum.json_de(httpx.Response(200, content=b""), "x"))
check(isinstance(e, RespostaInvalida), "json_de: HTTP 200 de corpo vazio -> RespostaInvalida")
e = erro_de(lambda: comum.json_de(httpx.Response(200, text="<html>erro</html>"), "x"))
check(isinstance(e, RespostaInvalida), "json_de: pagina HTML com HTTP 200 -> RespostaInvalida")
e = erro_de(lambda: datasets._data({"status": 500, "error": "Internal Server Error"}))
check(isinstance(e, RespostaInvalida) and "Internal Server Error" in str(e),
      f"_data: envelope de erro com HTTP 200 -> RespostaInvalida (antes: [] = 'sem dados'): {e!r}")
e = erro_de(lambda: datasets._data({"data": None}))
check(isinstance(e, RespostaInvalida), "_data: {'data': null} -> RespostaInvalida")
check(datasets._data({"data": []}) == [] and datasets._data([]) == [], "_data: lista vazia num envelope correto = vazio legitimo")


# ======================================================= paginacao
def pagina_por_numero(paginas, padrao=None):
    def h(req):
        p = int(req.url.params.get("pagina", "1"))
        r = paginas.get(p, padrao if padrao is not None else {"data": []})
        return r if isinstance(r, httpx.Response) else js(r)
    return h


def le(handler, **kw):
    limpa()
    c = cliente(handler)
    return list(comum.paginar_json(c, "https://api.teste/x", tamanho=kw.pop("tamanho", 3), **kw))


e = erro_de(lambda: le(pagina_por_numero({1: {"data": [1, 2, 3], "qtd_registros": 7},
                                          2: {"data": [4, 5, 6], "qtd_registros": 7}})))
check(isinstance(e, RespostaInvalida) and "truncada" in str(e),
      f"paginacao: pagina vazia antes do total informado -> RespostaInvalida (antes: fim): {e!r}")

rows = le(pagina_por_numero({1: {"data": [1, 2, 3, 4, 5], "qtd_registros": 5}}), tamanho=5)
check(rows == [1, 2, 3, 4, 5] and len(PEDIDOS) == 1, "paginacao: total atingido encerra sem pedido extra")

rows = le(pagina_por_numero({1: {"data": [1, 2]}, 2: {"data": [3]}}))
check(rows == [1, 2, 3] and len(PEDIDOS) == 3,
      "paginacao sem total: pagina CURTA nao encerra (o servidor pode limitar o tamanho) — so a vazia")

e = erro_de(lambda: le(lambda req: js({"data": [1, 2, 3]})))
check(isinstance(e, RespostaInvalida) and "repetiu" in str(e),
      f"paginacao: API que ignora 'pagina' e devolve exatamente o tamanho pedido -> RespostaInvalida: {e!r}")

rows = le(lambda req: js({"data": [1, 2, 3]}), tamanho=5)
check(rows == [1, 2, 3], "paginacao: API que devolve tudo de uma vez (bloco menor que o pedido) -> fim ao repetir")

rows = le(pagina_por_numero({1: {"data": [1, 2, 3]}, 2: {"data": [4, 5]}}, padrao={"data": [4, 5]}))
check(rows == [1, 2, 3, 4, 5] and len(PEDIDOS) == 3,
      f"paginacao: API que repete a ULTIMA pagina alem do fim -> fim (sem ir ate MAX_PAGINAS): {len(PEDIDOS)} pedidos")
e = erro_de(lambda: le(pagina_por_numero({1: {"data": [1, 2, 3], "qtd_registros": 9}, 2: {"data": [4, 5, 6]}},
                                         padrao={"data": [4, 5, 6]})))
check(isinstance(e, RespostaInvalida) and "repetiu a anterior" in str(e),
      f"paginacao: pagina repetida antes do total informado -> RespostaInvalida: {e!r}")

e = erro_de(lambda: le(lambda req: js({"data": []}), exige_linhas=True))
check(isinstance(e, PaginaDeErro), "paginacao: exige_linhas e 1a pagina vazia -> PaginaDeErro")

rows = le(pagina_por_numero({1: {"data": [1, 2, 3]}, 2: {"data": [4, 5, 6]}, 3: {"data": [7]}},
                            padrao={"data": [1, 2, 3]}))
check(rows == [1, 2, 3, 4, 5, 6, 7] and len(PEDIDOS) == 4,
      f"paginacao: API que volta a 1a pagina depois do fim -> fim (antes: falha 'repetiu a 1a'): {rows}")
rows = le(pagina_por_numero({1: {"data": [1, 2, 3]}, 2: {"data": [4]}}, padrao=httpx.Response(400)))
check(rows == [1, 2, 3, 4], f"paginacao: 4xx logo depois de uma pagina curta = fim da lista: {rows}")
e = erro_de(lambda: le(pagina_por_numero({1: {"data": [1, 2, 3]}}, padrao=httpx.Response(400))))
check(isinstance(e, httpx.HTTPStatusError), f"paginacao: 4xx depois de pagina CHEIA continua erro: {e!r}")
rows = le(pagina_por_numero({1: {"data": [1, 2, 3], "qtdRegistros": 3}, 2: {"data": [4, 5, 6], "qtdRegistros": 3}}),
          chave_tamanho="qtdRegistros")
check(rows == [1, 2, 3, 4, 5, 6],
      f"paginacao: 'qtdRegistros' que so ecoa o tamanho pedido nao vira total (antes: parava na 1a pagina): {rows}")

limpa()
c = cliente(lambda req: httpx.Response(200, text="<html>Bad Gateway</html>"))
e = erro_de(lambda: comum.json_de(c.get("https://api.teste/x"), "x"))
check(isinstance(e, PaginaDeErro), f"json_de: HTML no lugar do JSON -> PaginaDeErro (todas as tentativas): {e!r}")
check(isinstance(erro_de(lambda: comum.lista_json({"status": 500, "error": "x"}, "data", "x")), PaginaDeErro)
      and type(erro_de(lambda: comum.lista_json({"itens": []}, "data", "x"))) is RespostaInvalida,
      "lista_json: envelope de erro -> PaginaDeErro; outro formato -> RespostaInvalida (uma tentativa so)")
n = []


def _formato():
    n.append(1)
    raise RespostaInvalida("x")


def _pagina_erro():
    n.append(1)
    raise PaginaDeErro("x")


e = erro_de(lambda: comum.tentar(_formato, tentativas=3))
check(type(e) is RespostaInvalida and len(n) == 1, f"tentar: formato fora do esperado nao e repetido na hora ({len(n)}x)")
n.clear()
e = erro_de(lambda: comum.tentar(_pagina_erro, tentativas=3))
check(isinstance(e, PaginaDeErro) and len(n) == 3, f"tentar: pagina de erro e repetida ({len(n)}x)")
check(comum.aviso_sem_dados(comum.texto_html("<p>A pesquisa não retornou resultados.</p>"))
      and comum.aviso_sem_dados("Nenhuma despesa encontrada") and comum.aviso_sem_dados("Não foram localizados registros")
      and not comum.aviso_sem_dados(comum.texto_html(
          "<script>var t={sEmptyTable:'Nenhum registro encontrado'}</script><body>Erro ao consultar</body>")),
      "frases de 'sem dados': mais avisos reconhecidos; texto de <script> (DataTables) nao conta")

rows = le(lambda req: httpx.Response(204))
check(rows == [], "paginacao: 204 na 1a pagina = vazio legitimo")

e = erro_de(lambda: le(pagina_por_numero({1: {"data": [1, 2, 3]}}, padrao=httpx.Response(500))))
check(isinstance(e, ErroTransitorio), f"paginacao: 500 persistente na pagina 2 -> ErroTransitorio (antes: fim): {e!r}")

e = erro_de(lambda: le(pagina_por_numero({1: {"data": [1, 2, 3]}, 2: {"erro": "x"}})))
check(isinstance(e, RespostaInvalida), "paginacao: envelope de erro no meio -> RespostaInvalida")

# ======================================================= numeros, datas, meses
casos = {"1.641": 1641.0, "1.641,70": 1641.7, "9,328.00": 9328.0, "12.5": 12.5, "0.641": 0.641,
         "1.234.567": 1234567.0, "R$ (1.234,56)": -1234.56, "-5": -5.0, "abc": None, "": None, "1,5": 1.5}
res = {k: comum.numero(k) for k in casos}
check(res == casos, f"numero (formato detectado): {res}")
check(comum.numero("1.641", decimal=",") == 1641.0 and comum.numero("19.380,10", decimal=",") == 19380.1
      and comum.numero("R$ 0,50", decimal=",") == 0.5, "numero pt-BR estrito ('1.641' -> 1641)")
check(tcm._num("1.641,70") == 1641.7 and tcm._num("9,328.00") == 9328.0 and tcm._num("1.500") == 1.5
      and tcm._num(" texto ") == "texto",
      "TCM _num: decimal = ultimo separador; '1.500' continua 1.5 (como nos arquivos ja coletados)")
check(comum.ano_mes("2025-01-31T00:00:00") == (2025, 1) and comum.ano_mes("31/01/2025") == (2025, 1)
      and comum.ano_mes("2025-01-31T00:00:00.000-03:00") == (2025, 1) and comum.ano_mes("") is None,
      "ano_mes: ISO e dd/mm/aaaa")
check(isinstance(erro_de(lambda: comum.ano_mes("2025/01/31")), RespostaInvalida)
      and isinstance(erro_de(lambda: comum.ano_mes("31/13/2025")), RespostaInvalida),
      "ano_mes: formato desconhecido ou mes invalido -> RespostaInvalida")
m = comum.meses((2024, 11), (2025, 1), com_13=True)
check([(p["ano"], p["mes"]) for p in m] == [(2024, 11), (2024, 12), (2024, 13), (2025, 1)],
      "meses com 13o: o 13 vem logo depois de dezembro")
check(comum.chave_mes(2025, 13) == (2025, 12), "chave_mes: 13 conta como dezembro")

# ======================================================= datasets: datas e filtros
cd = comum.ContaDatas("teste", "d")
check(cd.mes({"d": "2025-02-10T00:00:00"}) == (2025, 2) and cd.mes({"d": "10/02/2025"}) == (2025, 2)
      and cd.mes({"d": None}) is None and cd.mes({"outro": 1}) is None and cd.mes({"d": "31/12/9999"}) is None
      and cd.mes({"d": "00/00/0000"}) is None and (cd.lidas, cd.sem_data, cd.invalidas) == (6, 2, 2),
      "ContaDatas: ISO e dd/mm/aaaa; data nula, campo ausente e data absurda ficam fora (contadas)")
check(erro_de(cd.confere) is None, "ContaDatas: algumas linhas fora de qualquer periodo -> so aviso, nao derruba")
cd = comum.ContaDatas("teste", "d")
for v in ("fev/2025", "mar/2025", "10/02/2025"):
    cd.mes({"d": v})
check(isinstance(erro_de(cd.confere), RespostaInvalida),
      "ContaDatas: maioria em formato desconhecido -> RespostaInvalida (a API mudou o formato)")
cd = comum.ContaDatas("teste", "d")
for v in (None, "", "31/12/9999"):
    cd.mes({"d": v})
check(isinstance(erro_de(cd.confere), RespostaInvalida), "ContaDatas: nenhuma linha com data valida -> RespostaInvalida")
cd = comum.ContaDatas("teste", "d", estrito=False)
cd.mes({"d": "A definir"})
check(erro_de(cd.confere) is None, "ContaDatas nao estrito (lista pequena): data estranha so gera aviso")


def transf_rec(linhas):
    def h(req):
        if req.url.path.endswith("/transferencia-recursos"):
            p = int(req.url.params["pagina"])
            return js({"data": linhas if p == 1 else [], "qtd_registros": len(linhas)})
        return httpx.Response(404)
    return h


limpa()
rotas(transf_rec([{"dt_despesa": "2025-01-15T00:00:00", "orgao": "SEDUC"},
                  {"dt_despesa": "15/02/2025", "orgao": "SEDUC"}, {"dt_despesa": None, "orgao": "X"}]))
rows = list(datasets.transf_rec_iter({"ano": 2025, "mes": 1}, None))
check(len(rows) == 1 and rows[0]["dt_despesa"].startswith("2025-01"), "transf_rec: data ISO entra no mes certo")
limpa()
rotas(transf_rec([{"dt_despesa": None}, {"dt_despesa": ""}]))
e = erro_de(lambda: list(datasets.transf_rec_iter({"ano": 2025, "mes": 1}, None)))
check(isinstance(e, RespostaInvalida), f"transf_rec: nenhuma linha com data -> RespostaInvalida (nao 'sem dados'): {e!r}")
limpa()
rotas(transf_rec([{"dt_despesa": "15/01/2025", "orgao": "A"}, {"dt_despesa": "15/01/2205", "orgao": "B"},
                  {"dt_despesa": "10/01/2025", "orgao": "C"}, {"orgao": "D"}]))
e = erro_de(lambda: PEDIDOS.append(list(datasets.transf_rec_iter({"ano": 2025, "mes": 1}, None))))
check(e is None and [r["orgao"] for r in PEDIDOS[-1]] == ["A", "C"],
      f"transf_rec: UMA linha com data absurda (ou sem o campo) fica fora — o ano nao falha mais inteiro: {e!r}")
limpa()
rotas(transf_rec([{"dt_despesa": "jan/2025"}, {"dt_despesa": "fev/2025"}, {"dt_despesa": "15/01/2025"}]))
e = erro_de(lambda: list(datasets.transf_rec_iter({"ano": 2025, "mes": 1}, None)))
check(isinstance(e, RespostaInvalida) and "formato" in str(e),
      f"transf_rec: maioria das datas em formato novo -> RespostaInvalida: {e!r}")

limpa()
rotas(lambda req: js({"message": "erro interno"}))
e = erro_de(lambda: list(datasets.empenhos_iter({"ano": 2025, "mes": 1}, None)))
check(isinstance(e, RespostaInvalida), f"empenhos: envelope de erro -> RespostaInvalida (antes: 0 linhas): {e!r}")


def diarias(paginas):
    def h(req):
        p = int(req.url.params.get("pagina", "1"))
        return js({"data": [{"dt_diaria": d, "orgao": "X"} for d in paginas.get(p, [])]})
    return h


pag_orig, antigas_orig = datasets.PAGE_SIZE, datasets._DIARIAS_PAGINAS_ANTIGAS
datasets.PAGE_SIZE, datasets._DIARIAS_PAGINAS_ANTIGAS = 2, 1  # para cedo depois de 2 linhas antigas seguidas
try:
    recorte = {"ano_ini": 2025, "mes_ini": 2, "ano_fim": 2025, "mes_fim": 3}
    limpa()
    rotas(diarias({1: ["15/03/2025", "10/02/2025"], 2: ["15/01/2025", "15/12/2024"], 3: ["15/11/2024", "15/10/2024"]}))
    rows = list(datasets.diarias_iter(recorte, None))
    check(len(rows) == 2 and len(PEDIDOS) == 2, f"diarias: ordem decrescente confirmada -> para cedo ({len(PEDIDOS)} paginas)")
    limpa()
    rotas(diarias({1: ["15/01/2025", "15/03/2025"], 2: ["15/12/2024", "15/11/2024"], 3: ["15/10/2024", "15/09/2024"]}))
    rows = list(datasets.diarias_iter(recorte, None))
    check(len(rows) == 1 and len(PEDIDOS) == 2,
          f"diarias: uma inversao de ordem nao obriga a ler tudo (antes: todas as paginas) ({len(PEDIDOS)} pedidos)")
    limpa()
    rotas(diarias({1: ["15/10/2024", "15/11/2024"], 2: ["15/12/2024", "15/01/2025"], 3: ["15/02/2025", "15/03/2025"],
                   4: ["15/04/2025"]}))
    rows = list(datasets.diarias_iter(recorte, None))
    check(len(rows) == 2 and len(PEDIDOS) == 5,
          f"diarias: ordem crescente (antigas primeiro) -> nao para antes do recorte ({len(rows)} linhas, {len(PEDIDOS)} pedidos)")
    limpa()
    rotas(diarias({1: ["15/03/2025", "31/12/9999"], 2: ["10/02/2025", "15/01/2025"], 3: ["15/12/2024", "15/11/2024"]}))
    e = erro_de(lambda: PEDIDOS.append(list(datasets.diarias_iter(recorte, None))))
    check(e is None and len(PEDIDOS[-1]) == 2, f"diarias: data absurda numa linha fica fora, sem derrubar o recorte: {e!r}")
finally:
    datasets.PAGE_SIZE, datasets._DIARIAS_PAGINAS_ANTIGAS = pag_orig, antigas_orig

lim_orig = datasets.LIMITE_BIM
datasets.LIMITE_BIM = 3
try:
    limpa()
    rotas(lambda req: js({"data": [{"orgao": "A"}] * 3}))
    e = erro_de(lambda: list(datasets.bens_imoveis_iter({}, None)))
    check(isinstance(e, RespostaInvalida) and "limite" in str(e),
          f"bens imoveis: resposta com exatamente o qtdRegistros pedido -> RespostaInvalida (corte): {e!r}")
finally:
    datasets.LIMITE_BIM = lim_orig

# ======================================================= PNCP: contratos
CNPJ = "05054937000163"


def contratos(paginas):
    def h(req):
        if "/contratos" in req.url.path:
            r = paginas.get(int(req.url.params["pagina"]))
            return r if isinstance(r, httpx.Response) else js(r)
        return httpx.Response(404)
    return h


def ctr(seq, processo="P"):
    return {"numeroControlePncpCompra": f"{CNPJ}-1-{seq:06d}/2025", "processo": processo}


limpa()
rotas(contratos({1: {"data": [ctr(1)], "totalPaginas": 2, "totalRegistros": 2}, 2: httpx.Response(429)}))
e = erro_de(lambda: datasets._pncp_contratos_list(2025, CNPJ))
check(isinstance(e, ErroTransitorio) and not any(k.startswith("pncp:") for k in folha._cache),
      f"PNCP: 429 de corpo vazio na pagina 2 -> ErroTransitorio e nada no cache (antes: lista parcial): {e!r}")
limpa()
rotas(contratos({1: httpx.Response(204)}))
check(datasets._pncp_contratos_list(2025, CNPJ) == [], "PNCP: 204 na 1a pagina = sem contratos no ano")
limpa()
rotas(contratos({1: httpx.Response(200, content=b"")}))
check(isinstance(erro_de(lambda: datasets._pncp_contratos_list(2025, CNPJ)), RespostaInvalida),
      "PNCP: HTTP 200 de corpo vazio -> RespostaInvalida")
limpa()
rotas(contratos({1: {"data": [ctr(1)]}}))
check(isinstance(erro_de(lambda: datasets._pncp_contratos_list(2025, CNPJ)), RespostaInvalida),
      "PNCP: pagina sem 'totalPaginas' -> RespostaInvalida")
limpa()
rotas(contratos({1: {"data": [ctr(1)], "totalPaginas": 1, "totalRegistros": 3}}))
check(isinstance(erro_de(lambda: datasets._pncp_contratos_list(2025, CNPJ)), RespostaInvalida),
      "PNCP: menos contratos que totalRegistros -> RespostaInvalida")
limpa()
rotas(contratos({1: {"data": [ctr(1)], "totalPaginas": 2, "totalRegistros": 2}, 2: httpx.Response(204)}))
check(isinstance(erro_de(lambda: datasets._pncp_contratos_list(2025, CNPJ)), RespostaInvalida),
      "PNCP: 204 numa pagina que o total diz existir -> RespostaInvalida")
limpa()
rotas(contratos({1: {"data": [ctr(1)], "totalPaginas": 2, "totalRegistros": 2},
                 2: {"data": [ctr(2)], "totalPaginas": 2, "totalRegistros": 2}}))
check(len(datasets._pncp_contratos_list(2025, CNPJ)) == 2, "PNCP: duas paginas completas")

limpa()
rotas(lambda req: httpx.Response(204))
list(datasets.pncp_contratos_iter({"ano": 2025}, None))
check(len(PEDIDOS) == len(datasets.PNCP_CNPJS), "PNCP: sem selecao de orgaos = todos os CNPJs (antes: nenhum)")

# ======================================================= PNCP: anexos
ARQUIVOS = {
    31: [{"sequencialDocumento": 1, "titulo": "Edital.pdf"}, {"sequencialDocumento": 2, "titulo": "Ata 01.2025"},
         {"sequencialDocumento": 3, "titulo": "../../etc/passwd"}, {"titulo": "sem sequencial"},
         {"sequencialDocumento": 4, "titulo": "Edital.pdf"}],
    32: [{"sequencialDocumento": 1, "titulo": "Termo"}],
    33: [{"sequencialDocumento": 1, "titulo": "Contrato.docx"}],
}


def pncp(lista_ctr, arquivos):
    def h(req):
        if "/contratos" in req.url.path:
            return js({"data": lista_ctr, "totalPaginas": 1, "totalRegistros": len(lista_ctr)})
        if req.url.path.endswith("/arquivos"):
            seq = int(req.url.path.split("/")[-2])
            return js(arquivos[seq]) if seq in arquivos else httpx.Response(500)
        return httpx.Response(404)
    return h


limpa()
rotas(pncp([ctr(31, "1234/2025"), ctr(31, "1234/2025"), ctr(32, "1234/2025"), ctr(33, "../x"), ctr(34, "P34")], ARQUIVOS))
itens = list(datasets.pncp_contratos_docs({"ano": 2025}, ["SEDUC"]))
docs = [i for i in itens if "falha" not in i]
falhas_itens = [i["falha"] for i in itens if "falha" in i]
nomes = [(d["sub"], d["nome"], d["nome_antigo"], d.get("sub_antigo")) for d in docs]
check(nomes[:4] == [("1234_2025", "1-Edital.pdf", "Edital.pdf", None),
                    ("1234_2025", "2-Ata_01_2025", "Ata 01.2025", None),
                    ("1234_2025", "3-etc_passwd", "../../etc/passwd", None),
                    ("1234_2025", "4-Edital.pdf", "Edital.pdf", None)],
      f"PNCP anexos: nome '<sequencial>-<titulo seguro>', sem extensao inventada, nome_antigo exato: {nomes[:4]}")
check(len({d["nome"] for d in docs if d["sub"] == "1234_2025"}) == 4,
      "PNCP anexos: dois 'Edital.pdf' da mesma compra nao se sobrescrevem mais")
check(all("/" not in d["nome"] and ".." not in d["nome"] and "/" not in d["sub"] and ".." not in d["sub"] for d in docs),
      "PNCP anexos: titulo/processo com '/' ou '..' nao cria pasta")
check(nomes[4] == ("1234_2025_2025-32", "1-Termo", "Termo.pdf", "1234_2025"),
      f"PNCP anexos: 2a compra com o mesmo processo ganha pasta propria (+ sub_antigo): {nomes[4]}")
check(nomes[5] == ("x", "1-Contrato.docx", "Contrato.docx", ".._x"), f"PNCP anexos: processo '../x' saneado: {nomes[5]}")
check(docs[0]["url"].endswith(f"/orgaos/{CNPJ}/compras/2025/31/arquivos/1") and docs[0]["orgao"] == "SEDUC",
      "PNCP anexos: url e orgao")
check(len(falhas_itens) == 2 and any("sem sequencialDocumento" in f for f in falhas_itens)
      and any("2025-34" in f and "P34" in f for f in falhas_itens),
      f"PNCP anexos: lista indisponivel vira item {{'falha'}} com a referencia do processo: {falhas_itens}")
check(datasets.nome_anexo(5, "RELATORIO.PDF") == "5-RELATORIO.pdf" and datasets.nome_anexo(6, "") == "6-arquivo",
      "PNCP anexos: extensao conhecida em minusculas; titulo vazio")

def pncp_status(lista_ctr, status):
    def h(req):
        if "/contratos" in req.url.path:
            return js({"data": lista_ctr, "totalPaginas": 1, "totalRegistros": len(lista_ctr)})
        if req.url.path.endswith("/arquivos"):
            return httpx.Response(status)
        return httpx.Response(404)
    return h


limpa()
rotas(pncp_status([ctr(100 + i) for i in range(7)], 503))
itens = list(datasets.pncp_contratos_docs({"ano": 2025}, ["SEDUC"]))
pedidos_anexos = [p for p in PEDIDOS if p.url.path.endswith("/arquivos")]
check(len(itens) == 7 and all("falha" in i for i in itens) and len(pedidos_anexos) == 5 * 2,
      f"PNCP anexos: pncp-api fora do ar (503) -> depois de 5 falhas seguidas nao insiste ({len(pedidos_anexos)} pedidos)")
limpa()
rotas(pncp_status([ctr(100 + i) for i in range(7)], 500))
itens = list(datasets.pncp_contratos_docs({"ano": 2025}, ["SEDUC"]))
pedidos_anexos = [p for p in PEDIDOS if p.url.path.endswith("/arquivos")]
check(len(itens) == 7 and all("falha" in i for i in itens) and len(pedidos_anexos) == 7 * 2,
      f"PNCP anexos: erro 500 de cada compra nao dispara o disjuntor — as seguintes continuam consultadas "
      f"({len(pedidos_anexos)} pedidos)")

limpa()
rotas(pncp([ctr(31)], ARQUIVOS))
get_orig = datasets._get_json
datasets._get_json = lambda *a, **k: (_ for _ in ()).throw(SoftTimeLimitExceeded())
try:
    e = erro_de(lambda: list(datasets.pncp_contratos_docs({"ano": 2025}, ["SEDUC"])))
finally:
    datasets._get_json = get_orig
check(isinstance(e, SoftTimeLimitExceeded), "PNCP anexos: limite de tempo da tarefa passa direto (nao vira 'falha')")


def pncp_sem_compra(lista_ctr):
    base = pncp(lista_ctr, ARQUIVOS)

    def h(req):
        if req.url.path.endswith("/compras/2025/40/arquivos"):
            return httpx.Response(404, json={"message": "Compra não encontrada"})
        return base(req)
    return h


limpa()
rotas(pncp_sem_compra([ctr(40), ctr(33)]))
itens = list(datasets.pncp_contratos_docs({"ano": 2025}, ["SEDUC"]))
check([i.get("nome") for i in itens] == ["1-Contrato.docx"],
      f"PNCP anexos: compra que o pncp-api nao conhece (404) = sem anexos, nao falha a cada execucao: {itens}")

# ======================================================= transf. voluntarias: documentos
limpa()
folha._cache["canon:siglas"] = (time.monotonic(), {transparencia._chave("SECRETARIA X"): "SX"})
transparencia._canon_falhou_em = None


def instrumentos(req):
    p = int(req.url.params.get("pagina", "1"))
    linhas = [{"nomeConcedente": "SECRETARIA X", "numeroAno": "010/2017", "idinstrumento": 5,
               "documentoTermoInstrumentoS3ID": "abc", "documentoPlanoTrabalhoS3ID": None}]
    return js({"data": linhas if p == 1 else []})


rotas(instrumentos)
itens = list(datasets.transf_vol_docs({}, None))
check(itens == [{"url": f"{datasets.TV_BASE}/transferencias-voluntarias/instrumentos/documentos/abc/pdf",
                 "orgao": "SX", "sub": "010_2017", "nome": "termo.pdf", "nome_antigo": "termo.pdf"}],
      f"transf. voluntarias: item com nome_antigo (e sem sub_antigo quando a pasta nao muda): {itens}")
limpa()
rotas(lambda req: js({"data": []}))
e = erro_de(lambda: list(datasets.transf_vol_docs({}, None)))
check(isinstance(e, RespostaInvalida), "transf. voluntarias: lista de instrumentos vazia -> RespostaInvalida (tamanho recusado)")

# ======================================================= IOEPA
LISTAGEM = ('<html><head><title>www.ioepa.com.br - /pages/2024/</title></head><body><pre>'
            '<A HREF="/pages/">[To Parent Directory]</A><br><br>'
            '02/01/2024 08:01      1234567 <A HREF="/pages/2024/2024.01.02.DOE.pdf">2024.01.02.DOE.pdf</A><br>'
            '03/01/2024 09:15       234567 <A HREF="/pages/2024/2024.01.03%20EXTRA.pdf">2024.01.03 EXTRA.pdf</A><br>'
            '</pre></body></html>')


def ioepa(texto, status=200):
    return lambda req: httpx.Response(status, content=texto.encode("latin-1"))


limpa()
rotas(ioepa(LISTAGEM))
ed = datasets._diario_edicoes(2024)
check([x["arquivo"] for x in ed] == ["2024.01.02.DOE.pdf", "2024.01.03 EXTRA.pdf"] and ed[0]["data_edicao"] == "2024-01-02",
      "IOEPA: listagem de diretorio lida")
docs = list(datasets.diario_docs({"ano": 2024}, None))
check([(d["nome"], d["nome_antigo"]) for d in docs] == [("2024.01.02.DOE.pdf", "2024.01.02.DOE.pdf"),
                                                        ("2024.01.03_EXTRA.pdf", "2024.01.03 EXTRA.pdf")],
      "IOEPA: nome seguro + nome_antigo")
limpa()
rotas(ioepa("<html><body>Service Unavailable</body></html>"))
check(isinstance(erro_de(lambda: datasets._diario_edicoes(2024)), RespostaInvalida),
      "IOEPA: pagina de erro com HTTP 200 -> RespostaInvalida (antes: ano sem edicoes)")
limpa()
rotas(ioepa('<html><head><title>www.ioepa.com.br - /pages/2031/</title></head><body><pre>'
            '<A HREF="/pages/">[To Parent Directory]</A></pre></body></html>'))
check(datasets._diario_edicoes(2031) == [], "IOEPA: listagem certa sem PDF = ano sem edicoes (legitimo)")
limpa()
rotas(ioepa(LISTAGEM.replace("02/01/2024 08:01", "1/2/2024 8:01 AM")))
check(isinstance(erro_de(lambda: datasets._diario_edicoes(2024)), RespostaInvalida),
      "IOEPA: PDF na listagem que a leitura nao reconhece -> RespostaInvalida")
limpa()
rotas(ioepa("", status=503))
check(isinstance(erro_de(lambda: datasets._diario_edicoes(2024)), ErroTransitorio), "IOEPA: 503 -> ErroTransitorio")

# ======================================================= folha / despesas (Executivo)
limpa()
rotas(lambda req: js({"data": {1: [1, 2], 2: [3]}.get(int(req.url.params["pagina"]), [])}))
rows = list(folha.iter_funcionarios(2025, 1, page_size=3))
check(rows == [1, 2, 3] and len(PEDIDOS) == 3, "folha: pagina curta nao encerra (antes: perdia a pagina 2)")
limpa()
rotas(lambda req: js({"status": 500, "error": "x"}))
check(isinstance(erro_de(lambda: list(folha.iter_funcionarios(2025, 1, page_size=3))), RespostaInvalida),
      "folha: envelope de erro -> RespostaInvalida (antes: 0 linhas)")
limpa()
check(isinstance(erro_de(lambda: folha.list_periods()), RespostaInvalida), "folha: periodos com envelope de erro -> RespostaInvalida")
limpa()
check(isinstance(erro_de(lambda: list(despesas.iter_rows(2025, 1))), RespostaInvalida),
      "despesas: envelope de erro -> RespostaInvalida (antes: 0 linhas)")

# ======================================================= transparencia
spec = transparencia.DatasetSpec("x", "mes", lambda: [{"ano": 2024, "mes": 13}, {"ano": 2025, "mes": 12},
                                                      {"ano": 2025, "mes": 13}, {"ano": 2026, "mes": 1}],
                                 lambda a, m: [], lambda r, s: iter(()))
check(transparencia.build_recortes(spec, (2025, 1), (2025, 12)) == [{"ano": 2025, "mes": 12}, {"ano": 2025, "mes": 13}],
      "recortes: mes 13 entra em jan..dez do proprio ano (antes: ficava de fora)")

chamadas = []
build_orig = transparencia._build_sigla_canon
transparencia._build_sigla_canon = lambda: chamadas.append(1) or {}
try:
    limpa()
    transparencia._canon_falhou_em = None
    a, b = transparencia._sigla_canon(), transparencia._sigla_canon()
    check(a == b == {} and len(chamadas) == 1, "siglas: API fora do ar -> mapa vazio em cache negativo (sem refazer a cada chamada)")
    transparencia._canon_falhou_em -= transparencia.CANON_FALHA_TTL + 1
    transparencia._build_sigla_canon = lambda: chamadas.append(1) or {"SX": "SX"}
    c1 = transparencia._sigla_canon()
    c2 = transparencia._sigla_canon()
    check(c1 == c2 == {"SX": "SX"} and len(chamadas) == 2 and transparencia._canon_falhou_em is None,
          "siglas: passado o cache negativo (~60 s), tenta de novo; mapa cheio fica no cache normal")
finally:
    transparencia._build_sigla_canon = build_orig

canon_orig = transparencia._sigla_canon
contagem = []
transparencia._sigla_canon = lambda: contagem.append(1) or {}
try:
    plano = transparencia.plano_todos(["SESPA", "ALEPA", "PCPA"])
    check(len(contagem) == 1 and any(s.startswith("alepa_") for s, _ in plano) and any(s == "folha" for s, _ in plano),
          f"plano 'todos os datasets': mapa de siglas obtido uma vez so ({len(contagem)} chamada)")
    contagem.clear()
    transparencia.orgaos_extras()
    check(len(contagem) == 1, "orgaos_extras: mapa de siglas obtido uma vez so")
finally:
    transparencia._sigla_canon = canon_orig


def orgaos(req):
    if "orgaos/atualizado" in req.url.path:
        return js({"status": 500, "error": "erro"})
    return js({"data": [{"orgao": "SECRETARIA X-SX", "sigla": "SX"}, {"orgao": "SEM SIGLA"}]})


limpa()
rotas(orgaos)
check(transparencia.nomes_oficiais() == [("SECRETARIA X", "SX")],
      "nomes_oficiais: envelope de erro na 1a API -> usa a 2a (antes: quebrava percorrendo o dict)")


def limite_de_tempo(**kw):
    raise SoftTimeLimitExceeded()


http_client.new_client = limite_de_tempo
check(isinstance(erro_de(transparencia.nomes_oficiais), SoftTimeLimitExceeded),
      "nomes_oficiais: limite de tempo da tarefa passa direto")

# ======================================================= ALEPA (SIGEP e paineis)
SIGEP = alepa.SIGEP


def linha_servidor(i):
    return (f"<tr><td>{i}</td><td>NOME {i}</td><td>CARGO</td><td>LOTACAO</td>"
            f'<td><a href="detalhecc.php?mat={i}">ver</a></td></tr>')


def pag_lista(ids, links=()):
    nav = "".join(f"<a href='/transp/frame_servidores.php?anoref=25&mes=01&b_nome=%&pg={p}'>{p}</a>" for p in links)
    return "<table>" + "".join(linha_servidor(i) for i in ids) + "</table>" + nav


DETALHE_OK = ("<html><b>NOME: </b>FULANO<br><table><tr><td>SALARIO BASE</td><td>R$ 1.234,56</td></tr>"
              "<tr><td>LIQUIDO</td><td>R$ 1.000,00</td></tr></table></html>")


def sigep(paginas, detalhes=None):
    def h(req):
        url = str(req.url)
        if req.method == "POST":
            return httpx.Response(200, text=paginas[0])
        if "frame_servidores" in url:
            return httpx.Response(200, text=paginas[int(req.url.params["pg"])])
        if "detalhecc" in url:
            return httpx.Response(200, text=(detalhes or {}).get(req.url.params["mat"], DETALHE_OK))
        return httpx.Response(404)
    return h


limpa()
c = cliente(sigep({0: pag_lista([1, 2], (1,)), 1: pag_lista([3], (2,)), 2: pag_lista([4])}))
lista = alepa._lista(c, 2025, 1)
check([x["matricula"] for x in lista] == ["1", "2", "3", "4"],
      "ALEPA folha: links de pagina lidos em todas as paginas (navegacao em janela)")
limpa()
c = cliente(sigep({0: pag_lista([1, 2], (1, 2)), 1: "<html><body>Service Unavailable</body></html>", 2: pag_lista([4])}))
check(isinstance(erro_de(lambda: alepa._lista(c, 2025, 1)), RespostaInvalida),
      "ALEPA folha: pagina intermediaria vazia -> RespostaInvalida (antes: servidores sumiam)")
limpa()
c = cliente(sigep({0: "<table><tr><th>Matrícula</th><th>Nome</th><th>Lotação</th></tr></table>"}))
check(alepa._lista(c, 2025, 1) == [], "ALEPA folha: a propria lista sem servidores = sem dados")
limpa()
c = cliente(sigep({0: "<html><body>Fatal error: Uncaught Exception</body></html>"}))
check(isinstance(erro_de(lambda: alepa._lista(c, 2025, 1)), RespostaInvalida),
      "ALEPA folha: 1a pagina de erro (HTTP 200) -> RespostaInvalida (antes: 'sem dados')")
limpa()
c = cliente(sigep({0: ""}, {"1": "<html><b>NOME: </b>FULANO<br>Erro ao consultar</html>"}))
check(isinstance(erro_de(lambda: alepa._detalhe(c, "detalhecc.php?mat=1")), RespostaInvalida),
      "ALEPA folha: detalhe sem nenhum valor em R$ -> RespostaInvalida")
limpa()
c = cliente(sigep({0: ""}, {"1": "<html><body>Pagina em manutencao</body></html>"}))
check(isinstance(erro_de(lambda: alepa._detalhe(c, "detalhecc.php?mat=1")), RespostaInvalida),
      "ALEPA folha: detalhe sem valores e sem o cabecalho do servidor -> RespostaInvalida")
limpa()
c = cliente(sigep({0: ""}, {"1": "<html><b>NOME: </b>FULANO<br><b>CARGO: </b>ASSESSOR<br><table></table></html>"}))
d = alepa._detalhe(c, "detalhecc.php?mat=1")
check(d == {"nome": "FULANO", "cargo": "ASSESSOR"},
      f"ALEPA folha: ficha com cabecalho e sem remuneracao no mes entra como esta (nao derruba o mes): {d!r}")
limpa()
c = cliente(sigep({0: ""}))
d = alepa._detalhe(c, "detalhecc.php?mat=1")
check(d.get("nome") == "FULANO" and d.get("salario_base") == 1234.56, f"ALEPA folha: detalhe com valores: {d}")
limpa()
c = cliente(lambda req: httpx.Response(503))
check(isinstance(erro_de(lambda: alepa._detalhe(c, "detalhecc.php?mat=1")), ErroTransitorio),
      "ALEPA folha: 503 no detalhe -> ErroTransitorio (antes: pagina de erro lida como detalhe)")

conc_orig = config.ALEPA_SIGEP_CONCURRENCY
config.ALEPA_SIGEP_CONCURRENCY = 2
try:
    limpa()
    rotas(sigep({0: pag_lista([1, 2])}))
    rows = list(alepa.folha_iter({"ano": 2025, "mes": 1}, None))
    check(len(rows) == 2 and rows[0]["salario_base"] == 1234.56, "ALEPA folha: lista + detalhes em paralelo")
    limpa()
    rotas(sigep({0: pag_lista([1, 2, 3])}, {"2": "<html>erro</html>"}))
    check(isinstance(erro_de(lambda: list(alepa.folha_iter({"ano": 2025, "mes": 1}, None))), RespostaInvalida),
          "ALEPA folha: detalhe que continua invalido na 2a passada derruba o mes (nao sai servidor sem remuneracao)")
    limpa()
    base_h, vez = sigep({0: pag_lista([1, 2, 3])}), []

    def instavel(req):
        if "detalhecc" in str(req.url) and req.url.params["mat"] == "2" and not vez:
            vez.append(1)
            return httpx.Response(200, text="<html>erro</html>")
        return base_h(req)
    rotas(instavel)
    e = erro_de(lambda: PEDIDOS.append(list(alepa.folha_iter({"ano": 2025, "mes": 1}, None))))
    check(e is None and sorted(r["matricula"] for r in PEDIDOS[-1]) == ["1", "2", "3"],
          f"ALEPA folha: ficha que falhou uma vez e repetida no fim — o mes fecha com todos: {e!r}")
finally:
    config.ALEPA_SIGEP_CONCURRENCY = conc_orig

TAB0 = ("<table><tr><th>Nome</th><th>Inicio</th></tr><tr><td>A</td><td>01/02/2024</td></tr></table>"
        "<a href='frame_estagio.php?nb=&cb=&lt=&pg=1'>2</a>")


def tabela(paginas):
    return lambda req: httpx.Response(200, text=paginas[int(req.url.params.get("pg", "0"))])


limpa()
rotas(tabela({0: TAB0, 1: "<table><tr><td>B</td><td>02/03/2024</td></tr></table>"}))
rows = list(alepa._tabela_sigep("frame_estagio.php"))
check([r["nome"] for r in rows] == ["A", "B"] and rows[0]["inicio"] == "2024-02-01", "ALEPA tabela SIGEP: duas paginas")
limpa()
rotas(tabela({0: TAB0, 1: "<html><body>Service Unavailable</body></html>"}))
check(isinstance(erro_de(lambda: list(alepa._tabela_sigep("frame_estagio.php"))), RespostaInvalida),
      "ALEPA tabela SIGEP: pagina de erro no meio -> RespostaInvalida (antes: tabela cortada pela metade)")
limpa()
rotas(tabela({0: "<table><tr><th>Nome</th><th>Inicio</th></tr></table>"}))
check(list(alepa._tabela_sigep("frame_estagio.php")) == [], "ALEPA tabela SIGEP: so o cabecalho = tabela vazia")
limpa()
rotas(tabela({0: "<html><body>Erro ao conectar</body></html>"}))
check(isinstance(erro_de(lambda: list(alepa._tabela_sigep("frame_estagio.php"))), RespostaInvalida),
      "ALEPA tabela SIGEP: 1a pagina sem a tabela -> RespostaInvalida")

limpa()
c = cliente(lambda req: js({"Message": "An error has occurred."}))
check(isinstance(erro_de(lambda: alepa._get(c, "dashboard55", "gridDashboardItem8")), RespostaInvalida),
      "ALEPA painel: JSON que nao e a grade -> RespostaInvalida")
GRADE_VAZIA = {"ItemData": {"DataStorageDTO": {"EncodeMaps": {}, "Slices": []}}, "ViewModel": {"Columns": []}}
limpa()
c = cliente(lambda req: js(GRADE_VAZIA))
check(list(alepa.linhas_grade(alepa._get(c, "d", "i"))) == [], "ALEPA painel: grade bem formada sem fatias = sem linhas")
per = [(p["ano"], p["mes"]) for p in alepa.folha_periods()]
check((2024, 13) in per and per.index((2024, 13)) == per.index((2024, 12)) + 1, "ALEPA folha: 13o salario nos periodos")

# ======================================================= SIGPLAN
check(list(sigplan._tabela("<html><body>Nenhum registro encontrado.</body></html>")) == [],
      "SIGPLAN: aviso de 'nenhum registro' = sem dados")
check(isinstance(erro_de(lambda: list(sigplan._tabela("<html><body>Erro de conexao</body></html>"))), RespostaInvalida),
      "SIGPLAN: pagina sem a tabela e sem aviso -> RespostaInvalida (antes: regiao sumia do CSV)")
T = "<table><thead><tr><th>Programa</th><th>Valor</th></tr></thead>{corpo}</table>"
check(list(sigplan._tabela(T.format(corpo="<tbody><tr><td>P1</td><td>1.234,56</td></tr></tbody>")))
      == [{"programa": "P1", "valor": 1234.56}], "SIGPLAN: tabela com tbody")
check(list(sigplan._tabela(T.format(corpo="<tr><td>P1</td><td>10,00</td></tr>"))) == [{"programa": "P1", "valor": 10.0}],
      "SIGPLAN: tabela sem tbody (linhas logo depois do cabecalho)")
check(isinstance(erro_de(lambda: list(sigplan._tabela("<table><thead></thead></table>"))), RespostaInvalida),
      "SIGPLAN: cabecalho sem colunas -> RespostaInvalida")
limpa()
c = cliente(lambda req: httpx.Response(503))
check(isinstance(erro_de(lambda: sigplan._consulta(c, {"fRelatorio": "X"})), ErroTransitorio) and len(PEDIDOS) == 3,
      "SIGPLAN: 503 -> 3 tentativas e ErroTransitorio")

# ======================================================= TCM-PA
check(tcm._decodifica("José;Sé".encode("cp1252")) == "José;Sé" and tcm._decodifica("José".encode()) == "José"
      and tcm._decodifica("﻿José".encode()) == "José",
      "TCM: CSV em UTF-8 (com/sem BOM) ou Windows-1252 sem perder os acentos (antes: errors='replace')")


check(list(tcm._registros("Nome;Valor\nA;1,50\n")) == [{"nome": "A", "valor": "1,50"}]
      and list(tcm._registros("Nome;Valor\n")) == [], "TCM: CSV com cabecalho (so o cabecalho = sem linhas)")
check(isinstance(erro_de(lambda: list(tcm._registros(""))), RespostaInvalida),
      "TCM: CSV exportado vazio (sem cabecalho) -> RespostaInvalida (antes: 'sem dados')")


def exportacao(csv_bytes=None, progresso=None):
    def h(req):
        url = str(req.url)
        if url.endswith("_export_ctrl.php"):
            return httpx.Response(200, text="<script>location='index.php?nmgp_opcao=csv&id=1';"
                                             "pb='/portalsc/_lib/tmp/sc_pb_abc.txt';</script>")
        if "nmgp_opcao=csv" in url:
            return httpx.Response(200, text="")
        if "sc_pb_abc" in url:
            return progresso if progresso is not None else js({"complete": True, "link": "/portalsc/_lib/tmp/x.csv"})
        if url.endswith("x.csv"):
            return httpx.Response(200, content=csv_bytes)
        return httpx.Response(404)
    return h


limpa()
txt = tcm._baixa_export(cliente(exportacao("José;1.641,70\n".encode("cp1252"))), "APP", "1", "tok")
check(txt == "José;1.641,70\n", "TCM: exportacao CSV completa")
limpa()
e = erro_de(lambda: tcm._baixa_export(cliente(exportacao(b"<html><body>Erro</body></html>")), "APP", "1", "tok"))
check(isinstance(e, RespostaInvalida), f"TCM: 'CSV' que e pagina HTML -> RespostaInvalida: {e!r}")
limpa()
e = erro_de(lambda: tcm._baixa_export(cliente(exportacao(progresso=httpx.Response(200, text="<html>"))), "APP", "1", "tok"))
check(isinstance(e, RespostaInvalida), "TCM: progresso que nao e JSON -> RespostaInvalida")
limpa()
e = erro_de(lambda: tcm._baixa_export(cliente(exportacao(progresso=js({"complete": True, "message": "falhou"}))),
                                      "APP", "1", "tok"))
check(isinstance(e, ErroTransitorio) and "exportacao sem arquivo" in str(e), "TCM: exportacao sem arquivo -> ErroTransitorio")
limpa()
e = erro_de(lambda: tcm.exporta_csv(cliente(lambda req: httpx.Response(200, text="<html>manutencao</html>")), "APP"))
check(isinstance(e, RespostaInvalida) and "sem exportacao" in str(e), "TCM: grade sem exportacao -> RespostaInvalida")
limpa()
e = erro_de(lambda: tcm.pesquisa_csv(cliente(lambda req: httpx.Response(
    200, text="<a href='x?script_case_init=99'>" if req.url.path.endswith("/") else "<html>sem form</html>")), "APP", {}))
check(isinstance(e, RespostaInvalida) and "F1" in str(e),
      f"TCM: pesquisa sem o formulario F1 -> RespostaInvalida (antes: grade vazia = 'sem dados'): {e!r}")

# ======================================================= TJPA (licitacoes e empenhos)
for corpo, esperado in (({"result": [1, 2]}, [1, 2]), ([3], [3]), ({"result": None}, [])):
    limpa()
    check(tjpa._get_lic(cliente(lambda req, b=corpo: js(b)), "anos") == esperado, f"TJPA licitacoes: {corpo} -> {esperado}")
limpa()
check(isinstance(erro_de(lambda: tjpa._get_lic(cliente(lambda req: js({"erro": "x"})), "anos")), RespostaInvalida),
      "TJPA licitacoes: JSON sem a lista -> RespostaInvalida (antes: percorria o objeto de erro)")
check(tjpa._ano_abertura({"dataAbertura": "15/03/2025"}) == 2025 and tjpa._ano_abertura({"dataAbertura": "2025-03-15T10:00:00"}) == 2025
      and tjpa._ano_abertura({}) is None, "TJPA licitacoes abertas: ano da abertura em dd/mm/aaaa ou ISO")
check(erro_de(lambda: tjpa._ano_abertura({"dataAbertura": "A definir"})) is None
      and tjpa._ano_abertura({"dataAbertura": "A definir"}) is None,
      "TJPA licitacoes abertas: data 'A definir' deixa so o item de fora (antes: todos os anos falhavam)")
limpa()
rotas(lambda req: js({"result": None}))
e = erro_de(tjpa.tjpa_lic_periods)
check(isinstance(e, PaginaDeErro), f"TJPA licitacoes: /anos sem nenhum ano -> falha (antes: tarefa 'concluida' vazia): {e!r}")


def tjpa_emp(resposta_api, pagina='<div user-token="TOK"></div>'):
    def h(req):
        if req.method == "GET":
            return httpx.Response(200, text=pagina)
        return resposta_api if isinstance(resposta_api, httpx.Response) else js(resposta_api)
    return h


EMP = {"data": {"buscaEmpenhoCredor": {"result": [
    {"administracao": {"codigo": "X", "nome": "N"}, "credor": {"cpfCnpj": "1", "nome": "C"},
     "dataEmpenho": "Fri Nov 27 2026 00:00:00 GMT-0300 (x)", "valor": 1}]}}}
limpa()
rotas(tjpa_emp(EMP))
rows = list(tjpa.tjpa_emp_iter({"ano": 2026, "mes": 11}, None))
check(len(rows) == 1 and rows[0]["data_empenho"] == "2026-11-27", "TJPA empenhos: resposta GraphQL normal")
limpa()
rotas(tjpa_emp({"errors": [{"message": "boom"}]}))
check(isinstance(erro_de(lambda: list(tjpa.tjpa_emp_iter({"ano": 2026, "mes": 11}, None))), RespostaInvalida),
      "TJPA empenhos: 'errors' do GraphQL -> RespostaInvalida")
limpa()
rotas(tjpa_emp({"data": None}))
check(isinstance(erro_de(lambda: list(tjpa.tjpa_emp_iter({"ano": 2026, "mes": 11}, None))), RespostaInvalida),
      "TJPA empenhos: resposta sem data.buscaEmpenhoCredor -> RespostaInvalida (antes: 0 linhas)")
limpa()
rotas(tjpa_emp(EMP, pagina="<html>manutencao</html>"))
check(isinstance(erro_de(lambda: list(tjpa.tjpa_emp_iter({"ano": 2026, "mes": 11}, None))), RespostaInvalida),
      "TJPA empenhos: pagina sem o token publico -> RespostaInvalida")
limpa()
rotas(tjpa_emp(httpx.Response(401)))
e = erro_de(lambda: list(tjpa.tjpa_emp_iter({"ano": 2026, "mes": 11}, None)))
posts = [p for p in PEDIDOS if p.method == "POST"]
check(isinstance(e, ErroTransitorio) and len(posts) == 3, f"TJPA empenhos: token recusado (401) -> pega outro token; esgotou -> ErroTransitorio: {e!r}")

# ======================================================= limite de tempo da tarefa (Celery)


class _WsQueCai:
    def close(self):
        raise SoftTimeLimitExceeded()


q = object.__new__(mppa._Qlik)
q.ws = _WsQueCai()
check(isinstance(erro_de(q.fecha), SoftTimeLimitExceeded), "MPPA: fecha() nao engole o limite de tempo da tarefa")
pasta_orig = spa_js._html_pasta
spa_js._html_pasta = lambda i: (_ for _ in ()).throw(SoftTimeLimitExceeded())
try:
    check(isinstance(erro_de(lambda: spa_js.arquivos_da_pasta("P")), SoftTimeLimitExceeded),
          "spa_js: pasta do Drive nao engole o limite de tempo da tarefa")
finally:
    spa_js._html_pasta = pasta_orig

print("\nFALHAS:", falhas)
raise SystemExit(1 if falhas else 0)
