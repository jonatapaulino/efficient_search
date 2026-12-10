"""TJPA: pagina vazia so no fim e normal; MPPA: ano que o painel nao tem vira 'sem dados'."""
from app import mppa, tjpa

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


# link da pagina 1 cita a pagina 4, mas a ultima real e a 3 (4 vem vazia)
ok = roda({1: pagina(2, (2, 4)), 2: pagina(2), 3: pagina(1), 4: pagina(0)})
check(len(ok) == 5, "pagina vazia so no fim (link cita uma a mais): aceita e traz as 5 linhas")
try:
    roda({1: pagina(2, (2, 4)), 2: pagina(2), 3: pagina(0), 4: pagina(1)})
    check(False, "pagina vazia no meio deve falhar")
except RuntimeError as e:
    check("no meio" in str(e), "pagina vazia no MEIO continua sendo falha (tenta de novo)")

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

print("\nFALHAS:", falhas)
raise SystemExit(1 if falhas else 0)
