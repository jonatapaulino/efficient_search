"""Erros comuns aos coletores e as tarefas.

ErroTransitorio: falha passageira da fonte (servidor fora do ar, 5xx, 429,
conexao interrompida). As tarefas tentam de novo com espera crescente (ver
TRANSIENT_ERRORS em tasks.py) e, esgotadas as tentativas, a unidade fica como
FAILED (visivel no painel e refeita na proxima coleta) — nunca como "sem dados".
"""


class ErroTransitorio(Exception):
    """Falha passageira da fonte: vale tentar de novo mais tarde."""


class RespostaInvalida(ErroTransitorio):
    """A fonte respondeu, mas fora do formato esperado: pagina de erro com
    HTTP 200, JSON sem a lista de registros, tabela sem cabecalho, pagina
    intermediaria vazia... Tratar como "sem dados" apagaria o periodo em
    silencio, entao e erro (e tentado de novo)."""
