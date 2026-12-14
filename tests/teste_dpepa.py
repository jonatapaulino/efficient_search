"""Defensoria: o mes da API e 0-based (janeiro=0); nunca gravar um mes sob o nome
de outro; pagina fora do formato / truncada nunca vira 'zero linhas' ou 'fim'."""
import json

import httpx

from app import coletores_comum as comum
from app import dpepa
from app.erros import ErroTransitorio, RespostaInvalida

comum._dormir = lambda s: None  # sem esperas entre tentativas

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


check([dpepa.mes_api(m) for m in (1, 2, 12)] == [0, 1, 11], "mes da API: janeiro=0, fevereiro=1, dezembro=11")

enviados = []


def falso(devolve_mes):
    def _p(client, metodo, caminho, params=None, corpo=None, chave=None):
        enviados.append(corpo)
        yield {"id": 1, "nome": "X", "mes": devolve_mes, "ano": 2025}
    return _p


original = dpepa._paginado
try:
    dpepa._paginado = falso("DEZ")
    linhas = list(dpepa.folha_iter({"ano": 2025, "mes": 12}, None))
    check(enviados[-1] == {"mes": 11, "ano": 2025} and len(linhas) == 1, "dezembro vira mes=11 na API (antes dava erro 400)")
    dpepa._paginado = falso("JAN")
    list(dpepa.folha_iter({"ano": 2025, "mes": 1}, None))
    check(enviados[-1] == {"mes": 0, "ano": 2025}, "janeiro vira mes=0 (antes nunca era baixado)")
    dpepa._paginado = falso("NOV")  # a API devolveu novembro quando pedi outubro
    try:
        list(dpepa.folha_iter({"ano": 2025, "mes": 10}, None))
        check(False, "mes trocado deve ser recusado")
    except RespostaInvalida as e:
        check("OUT" in str(e) and "NOV" in str(e), "trava: recusa gravar novembro sob o nome de outubro")
finally:
    dpepa._paginado = original


# ---- _paginado com respostas falsas (sem rede)
def cliente(respostas):
    """respostas: lista consumida em ordem; item = (status, corpo|None)."""
    fila = list(respostas)
    pedidos = []

    def handler(req):
        pedidos.append(req)
        status, corpo = fila.pop(0)
        if corpo is None:
            return httpx.Response(status)
        return httpx.Response(status, content=json.dumps(corpo).encode(), headers={"content-type": "application/json"})

    return httpx.Client(transport=httpx.MockTransport(handler)), pedidos


def pagina(itens, last, total=None, **extra):
    p = {"content": itens, "last": last, **extra}
    if total is not None:
        p["totalElements"] = total
    return p


def roda(respostas, chave=None):
    c, pedidos = cliente(respostas)
    try:
        return list(dpepa._paginado(c, "GET", "/x", chave=chave)), None, pedidos
    except Exception as e:  # o teste quer o tipo do erro
        return None, e, pedidos


linhas, e, ped = roda([(200, pagina([1, 2], False, 3)), (200, pagina([3], True, 3))])
check(linhas == [1, 2, 3] and [r.url.params["page"] for r in ped] == ["0", "1"], "duas paginas ate 'last'")

linhas, e, _ = roda([(200, {"status": 500, "error": "Internal Server Error"})])
check(isinstance(e, RespostaInvalida), f"JSON de erro com HTTP 200 -> RespostaInvalida (antes: zero linhas): {e!r}")

linhas, e, _ = roda([(200, {"content": [1]})])
check(isinstance(e, RespostaInvalida), f"pagina sem 'last' nem 'totalPages' -> RespostaInvalida (antes: fim): {e!r}")

linhas, e, _ = roda([(200, {"content": [1], "totalPages": 2}), (200, {"content": [2], "totalPages": 2})])
check(linhas == [1, 2], "sem 'last': usa 'totalPages'")

linhas, e, _ = roda([(200, pagina([1, 2], True, 5))])
check(isinstance(e, RespostaInvalida) and "truncada" in str(e), f"'last' com menos que totalElements -> RespostaInvalida: {e!r}")

linhas, e, _ = roda([(200, pagina([1], False, 3)), (200, pagina([], False, 3))])
check(isinstance(e, RespostaInvalida), f"pagina vazia no meio -> RespostaInvalida: {e!r}")

linhas, e, _ = roda([(200, pagina([], True, 0))])
check(linhas == [] and e is None, "pagina 0 vazia e 'last' = sem dados (legitimo)")

linhas, e, _ = roda([(204, None)])
check(linhas == [] and e is None, "HTTP 204 na pagina 0 = sem dados (legitimo)")

linhas, e, ped = roda([(503, None), (200, pagina([7], True, 1))])
check(linhas == [7] and len(ped) == 2, "HTTP 503 -> nova tentativa")

linhas, e, ped = roda([(503, None)] * 4)
check(isinstance(e, ErroTransitorio) and len(ped) == 4, f"503 em todas as tentativas -> ErroTransitorio: {e!r}")

linhas, e, ped = roda([(400, None)])
check(isinstance(e, httpx.HTTPStatusError) and len(ped) == 1, "HTTP 400 sobe na hora (sem nova tentativa)")

linhas, e, _ = roda([(200, {"notasEmpenho": None})], chave="notasEmpenho")
check(linhas == [] and e is None, "despesas: 'notasEmpenho' nulo na pagina 0 = sem notas no mes")

linhas, e, _ = roda([(200, {"mensagem": "erro"})], chave="notasEmpenho")
check(isinstance(e, RespostaInvalida), f"despesas: resposta sem 'notasEmpenho' -> RespostaInvalida: {e!r}")

linhas, e, _ = roda([(200, {"notasEmpenho": pagina([1], True, 1)})], chave="notasEmpenho")
check(linhas == [1], "despesas: pagina dentro de 'notasEmpenho'")

print("\nFALHAS:", falhas)
raise SystemExit(1 if falhas else 0)
