"""Erros comuns aos coletores e as tarefas.

ErroTransitorio: falha passageira da fonte (servidor fora do ar, 5xx, 429,
conexao interrompida). As tarefas tentam de novo com espera crescente (ver
TRANSIENT_ERRORS em tasks.py) e, esgotadas as tentativas, a unidade fica como
FAILED (visivel no painel e refeita na proxima coleta) — nunca como "sem dados".
"""


class ErroTransitorio(Exception):
    """Falha passageira da fonte: vale tentar de novo mais tarde."""


class RespostaInvalida(ErroTransitorio):
    """A fonte respondeu, mas fora do formato esperado: JSON sem a lista de
    registros, tabela sem cabecalho, campo que sumiu... Tratar como "sem dados"
    apagaria o periodo em silencio, entao e erro. Em geral nao muda sozinho (a
    API mudou): a tarefa tenta de novo UMA vez so (RETRIES_FORMATO em
    tasks.py) e comum.tentar nao repete — nao as MAX_RETRIES de uma falha
    passageira, que refariam a unidade inteira por ate uma hora."""


class PaginaDeErro(RespostaInvalida):
    """No lugar dos dados veio uma pagina ou corpo de erro: HTML com HTTP 200,
    corpo vazio, envelope {'status': 500, 'error': ...}, pagina vazia no meio
    da paginacao. Em geral passageiro (gateway, servidor reiniciando): tem
    todas as novas tentativas, como um 5xx."""
