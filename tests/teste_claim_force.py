"""Crawl forcado: cada pagina e visitada uma vez por execucao (sem fila infinita)."""
import uuid

from app import tasks
from app.database import SessionLocal, init_db

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


init_db()
a, b = uuid.uuid4(), uuid.uuid4()
url = "https://s.pa.gov.br/contratos/1/"
with SessionLocal() as s:
    check(tasks._claim_page(s, url, a) is True, "sem force: pagina nova pode ser raspada")
    s.commit()
    check(tasks._claim_page(s, url, b) is False, "sem force: outra rodada recente nao repete")
    check(tasks._claim_page(s, url, b, force=True) is True, "force: outra rodada repete a pagina")
    s.commit()
    check(tasks._claim_page(s, url, b, force=True) is False, "force: na MESMA execucao nao repete (corta o loop)")
    check(tasks._claim_page(s, url, a, force=True) is True, "force: execucao nova volta a visitar")
    s.commit()
raise SystemExit(1 if falhas else 0)
