"""Defensoria: o mes da API e 0-based (janeiro=0); nunca gravar um mes sob o nome de outro."""
from app import dpepa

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
    except RuntimeError as e:
        check("OUT" in str(e) and "NOV" in str(e), "trava: recusa gravar novembro sob o nome de outubro")
finally:
    dpepa._paginado = original

print("\nFALHAS:", falhas)
raise SystemExit(1 if falhas else 0)
