"""Novas tentativas das tarefas: RespostaInvalida de formato (a API mudou) tem
so RETRIES_FORMATO; pagina de erro (PaginaDeErro) e falha passageira seguem as
MAX_RETRIES do Celery — antes todo erro de formato refazia a unidade inteira
MAX_RETRIES vezes, com espera de ate 1 h entre elas."""
from celery.app.task import Task

from app import tasks
from app.erros import ErroTransitorio, PaginaDeErro, RespostaInvalida

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


agendadas = []
original = Task.retry
# o retry do Celery publicaria a mensagem no broker: aqui so registra o pedido
Task.retry = lambda self, *a, **k: agendadas.append((k.get("exc"), k.get("max_retries"))) or "agendou"


def tenta(tarefa, exc, retries):
    agendadas.clear()
    tarefa.push_request(retries=retries)
    try:
        return tarefa.retry(exc=exc, countdown=1), None
    except Exception as e:  # o teste quer o erro que encerra
        return None, e
    finally:
        tarefa.pop_request()


try:
    for tarefa in (tasks.fetch_dataset_mes, tasks.discover_dataset):
        nome = tarefa.name.rsplit(".", 1)[-1]
        r, e = tenta(tarefa, RespostaInvalida("formato"), 0)
        check(r == "agendou" and e is None and agendadas[0][1] is None,
              f"{nome}: erro de formato ganha {tasks.RETRIES_FORMATO} nova tentativa (sem mexer no max_retries do Celery)")
        r, e = tenta(tarefa, RespostaInvalida("formato"), tasks.RETRIES_FORMATO)
        check(isinstance(e, RespostaInvalida) and not agendadas,
              f"{nome}: erro de formato que se repete encerra a unidade (nao espera as MAX_RETRIES)")
        r, e = tenta(tarefa, PaginaDeErro("html no lugar do JSON"), 3)
        check(r == "agendou", f"{nome}: pagina de erro segue as MAX_RETRIES")
        r, e = tenta(tarefa, ErroTransitorio("503"), 3)
        check(r == "agendou", f"{nome}: falha passageira segue as MAX_RETRIES")
finally:
    Task.retry = original

print(f"\nFALHAS: {falhas}")
raise SystemExit(1 if falhas else 0)
