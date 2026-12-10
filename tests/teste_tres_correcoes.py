"""http->https nas paginas (com memoria do host), 'ultima pagina lida' que anda e
descarte de paginas de coletas ja encerradas."""
import uuid

import httpx

from app import http_client, tasks
from app.database import SessionLocal, init_db
from app.models import CrawledPage, JobStatus, ScrapingJob, Secretaria

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


init_db()

# ---------- 1. http -> https com memoria do host ----------
class _R:
    def __init__(self, t):
        self.text = t


class _Cli:
    def __init__(self):
        self.vistas = []

    def get(self, u):
        self.vistas.append(u)
        if u.startswith("http://"):
            raise httpx.ConnectTimeout("so responde em https")
        return _R("ok")


http_client.HOSTS_SO_HTTPS.clear()
c = _Cli()
r = http_client.get_com_https(c, "http://www.saude.pa.gov.br/a")
check(c.vistas == ["http://www.saude.pa.gov.br/a", "https://www.saude.pa.gov.br/a"] and r.text == "ok", f"cai para https: {c.vistas}")
c2 = _Cli()
http_client.get_com_https(c2, "http://www.saude.pa.gov.br/b")
check(c2.vistas == ["https://www.saude.pa.gov.br/b"], f"host lembrado: vai direto em https {c2.vistas}")
c3 = _Cli()
try:
    http_client.get_com_https(c3, "http://outro.pa.gov.br/x")
except httpx.ConnectTimeout:
    pass
check(c3.vistas[0].startswith("http://outro"), "outro host ainda tenta http primeiro")

# ---------- 3. ultima pagina lida anda a cada leitura ----------
job = uuid.uuid4()
url = "https://s.pa.gov.br/p"
with SessionLocal() as s:
    tasks._marca_lida(s, url, job)
    s.commit()
    t1 = s.get(CrawledPage, tasks._page_key(url)).crawled_at
with SessionLocal() as s:
    tasks._marca_lida(s, url, job)  # mesma coleta le de novo
    s.commit()
    t2 = s.get(CrawledPage, tasks._page_key(url)).crawled_at
check(t2 > t1, f"reler na mesma coleta atualiza o horario ({t1} -> {t2})")

# ---------- 2. paginas de coletas encerradas nao voltam ----------
with SessionLocal() as s:
    sec = Secretaria(sigla="TESTE3", url_base="https://t3.pa.gov.br")
    s.add(sec)
    s.flush()
    ok = ScrapingJob(secretaria_id=sec.id, status=JobStatus.COMPLETED)
    rodando = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING)
    s.add_all([ok, rodando])
    s.commit()
    id_ok, id_rodando = ok.id, rodando.id
check(tasks._job_encerrado(id_ok) is True, "job concluido = encerrado")
check(tasks._job_encerrado(id_rodando) is False, "job rodando = mantem")
check(tasks._job_encerrado(uuid.uuid4()) is False, "job desconhecido = mantem")
check(tasks._job_encerrado(None) is False and tasks._job_encerrado("lixo") is False, "id invalido = mantem")
raise SystemExit(1 if falhas else 0)
