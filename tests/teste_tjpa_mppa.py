"""TJPA: pagina vazia so no fim (e no maximo uma) e normal; MPPA: ano que o painel
nao tem vira 'sem dados', falha do WebSocket vira ErroTransitorio e registros
100% iguais nao se fundem mais numa linha so."""
from websocket import WebSocketTimeoutException

from app import coletores_comum as comum
from app import mppa, tjpa
from app.erros import ErroTransitorio, RespostaInvalida

comum._dormir = lambda s: None  # sem esperas entre tentativas

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


def pagina(n_servidores, links=()):
    linhas = "".join(
        f"<tr><td>1</td><td><span class='detalheServidor' matr='{i}' data-id='{i}'>NOME {i}</span></td>"
        f"<td>CARGO</td><td>LOTACAO</td><td>1.000,00</td><td>900,00</td></tr>" for i in range(n_servidores))
    cab = "<tr><th>#</th><th>Nome</th><th>Cargo</th><th>Lotacao</th><th>Bruto</th><th>Liquido</th></tr>"
    nav = "".join(f"<a href='x&pag={p}'>{p}</a>" for p in links)
    return f"<table class='tabelaDados'>{cab}{linhas}</table>{nav}"


def roda(paginas_html):
    original = tjpa._pagina
    tjpa._pagina = lambda client, ano, mes, tipo, pag: paginas_html[pag] if tipo == "1" else "A consulta não está disponível"
    try:
        return list(tjpa.tjpa_folha_iter({"ano": 2023, "mes": 12}, None))
    finally:
        tjpa._pagina = original


def erro_de(fn):
    try:
        fn()
    except Exception as e:  # o teste quer o tipo do erro
        return e
    return None


# link da pagina 1 cita a pagina 4, mas a ultima real e a 3 (4 vem vazia)
ok = roda({1: pagina(2, (2, 4)), 2: pagina(2), 3: pagina(1), 4: pagina(0)})
check(len(ok) == 5, "pagina vazia so no fim (link cita uma a mais): aceita e traz as 5 linhas")

e = erro_de(lambda: roda({1: pagina(2, (2, 4)), 2: pagina(2), 3: pagina(0), 4: pagina(1)}))
check(isinstance(e, ErroTransitorio) and "no meio" in str(e),
      f"pagina vazia no MEIO continua sendo falha (ErroTransitorio, tenta de novo): {e!r}")

e = erro_de(lambda: roda({1: pagina(2, (2, 5)), 2: pagina(2), 3: pagina(1), 4: pagina(0), 5: pagina(0)}))
check(isinstance(e, RespostaInvalida) and "vazias no fim" in str(e),
      f"DUAS paginas vazias no fim -> RespostaInvalida (antes aceitava qualquer numero): {e!r}")

check(roda({1: pagina(0)}) == [], "pagina 1 com a tabela vazia = sem servidores (legitimo)")

e = erro_de(lambda: roda({1: "<html><body>Erro interno</body></html>"}))
check(isinstance(e, RespostaInvalida),
      f"pagina 1 sem a tabela e sem o aviso do site -> RespostaInvalida (antes: 'sem dados'): {e!r}")

e = erro_de(lambda: roda({1: "<html><style>.tabelaDados td{color:red}</style><body>Erro interno</body></html>"}))
check(isinstance(e, RespostaInvalida),
      f"'tabelaDados' so no CSS/JS de uma pagina de erro nao vale como 'sem servidores' (precisa da tabela): {e!r}")

check(tjpa._numero("19.380,10") == 19380.1 and tjpa._numero("1.641") == 1641.0 and tjpa._numero("") is None,
      "TJPA: numeros pt-BR ('19.380,10', '1.641')")

# MPPA: o painel nao tem o ano -> sem linhas e sem insistir
chamadas = []


class FalsoQlik:
    def __init__(self, app):
        chamadas.append(app)

    def seleciona(self, campo, texto, numero=None):
        raise mppa._SemValor(f"Qlik: nao selecionou {campo}={texto}")

    def fecha(self):
        pass


original = mppa._Qlik
mppa._Qlik = FalsoQlik
try:
    linhas = list(mppa._tabela("orcamento", "Empenhos", 2019))
finally:
    mppa._Qlik = original
check(linhas == [] and len(chamadas) == 1, f"MPPA 2019 (ano inexistente): 0 linhas e sem 3 tentativas ({len(chamadas)} conexao)")


# MPPA: timeout/conexao fechada do WebSocket -> 3 tentativas e ErroTransitorio
conexoes = []


class QlikQueCai(FalsoQlik):
    def __init__(self, app):
        conexoes.append(app)

    def seleciona(self, campo, texto, numero=None):
        raise WebSocketTimeoutException("Connection timed out")


mppa._Qlik = QlikQueCai
try:
    e = erro_de(lambda: list(mppa._tabela("orcamento", "Empenhos", 2024)))
finally:
    mppa._Qlik = original
check(isinstance(e, ErroTransitorio) and len(conexoes) == 3 and "WebSocketTimeoutException" in str(e),
      f"MPPA: timeout do WebSocket -> 3 tentativas e ErroTransitorio (antes escapava cru): {e!r}")


class RpcFalso:
    """Motor do Qlik falso: guarda o hipercubo pedido e devolve a matriz."""

    def __init__(self, matriz):
        self.matriz, self.cubo = matriz, None

    def __call__(self, metodo, handle, params=None):
        if metodo == "CreateSessionObject":
            self.cubo = params[0]
            return {"qReturn": {"qHandle": 7}}
        if metodo == "GetLayout":
            return {"qLayout": {"qHyperCube": {"qSize": {"qcy": len(self.matriz)}}}}
        if metodo == "GetHyperCubeData":
            p = params[1][0]
            return {"qDataPages": [{"qMatrix": self.matriz[p["qTop"]:p["qTop"] + p["qHeight"]]}]}
        raise AssertionError(metodo)


def qlik_falso(matriz, campos_tabela, linhas_tabela=10):
    q = object.__new__(mppa._Qlik)  # sem conexao
    q.doc, q.rpc = 1, RpcFalso(matriz)
    q._qtr = [{"qName": "T", "qNoOfRows": linhas_tabela, "qFields": campos_tabela}]
    return q


CAMPOS = [
    {"qName": "T.Chave", "qKeyType": "PRIMARY_KEY", "qnRows": 10, "qnNonNulls": 10},
    {"qName": "T.Favorecido", "qKeyType": "NOT_KEY", "qnRows": 10, "qnNonNulls": 9, "qHasNull": True},
    {"qName": "T.Valor", "qKeyType": "NOT_KEY", "qnRows": 10, "qnNonNulls": 10, "qHasNull": False},
]
nomes = ["T.Chave", "T.Favorecido", "T.Valor"]
q = qlik_falso([], CAMPOS)
check(q.contador("T", nomes) == "T.Valor",
      "MPPA: contador = campo da propria tabela (nao chave) sem nulos")
check(qlik_falso([], CAMPOS[:2]).contador("T", nomes[:2]) is None,
      "MPPA: sem campo seguro -> sem contador (comportamento antigo)")

q = qlik_falso([[{"qText": "A"}, {"qText": "1"}, {"qNum": 2}],
                [{"qText": "B"}, {"qText": "5"}, {"qNum": 1}]], CAMPOS)
saida = list(q.hipercubo(["T.Favorecido", "T.Valor"], "T.Valor"))
medida = q.rpc.cubo["qHyperCubeDef"]["qMeasures"][0]["qDef"]["qDef"]
check(medida == "Count([T.Valor])" and [c[0]["qText"] for c in saida] == ["A", "A", "B"]
      and all(len(c) == 2 for c in saida),
      f"MPPA: 2 registros 100% iguais saem 2 vezes (Count no hipercubo): {[c[0]['qText'] for c in saida]}")
check([mppa._repeticoes(c) for c in ({"qNum": 3}, {"qNum": 0}, {"qNum": 2.5}, {"qNum": "NaN"}, {})] == [3, 1, 1, 1, 1],
      "MPPA: contagem invalida conta como 1 linha")


class QlikDemais:
    """Hipercubo com mais linhas que a tabela inteira (contagem errada)."""

    def __init__(self, app):
        pass

    def seleciona(self, *a, **k):
        pass

    def campos(self, tabela):
        return ["T.A"]

    def contador(self, tabela, campos):
        return "T.A"

    def linhas_da_tabela(self, tabela):
        return 2

    def hipercubo(self, campos, contador=None):
        for i in range(5):
            yield [{"qText": f"x{i}"}]

    def fecha(self):
        pass


mppa._Qlik = QlikDemais
try:
    lidas = []
    e = erro_de(lambda: lidas.extend(mppa._tabela("orcamento", "T", 2024)))
finally:
    mppa._Qlik = original
check(isinstance(e, RespostaInvalida) and "mais linhas" in str(e),
      f"MPPA: mais linhas que a tabela inteira -> RespostaInvalida: {e!r}")

print("\nFALHAS:", falhas)
raise SystemExit(1 if falhas else 0)
