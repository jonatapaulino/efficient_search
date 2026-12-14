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
def _cli(vistas):
    def h(req):
        vistas.append(str(req.url))
        if req.url.scheme == "http":
            raise httpx.ConnectTimeout("so responde em https", request=req)
        return httpx.Response(200, text="ok")
    return httpx.Client(transport=httpx.MockTransport(h))


http_client.HOSTS_SO_HTTPS.clear()
v1, v2, v3 = [], [], []
r, corpo = http_client.get_com_https(_cli(v1), "http://www.saude.pa.gov.br/a")
check(v1 == ["http://www.saude.pa.gov.br/a", "https://www.saude.pa.gov.br/a"] and corpo == b"ok", f"cai para https: {v1}")
http_client.get_com_https(_cli(v2), "http://www.saude.pa.gov.br/b")
check(v2 == ["https://www.saude.pa.gov.br/b"], f"host lembrado: vai direto em https {v2}")
try:
    http_client.get_com_https(_cli(v3), "http://outro.pa.gov.br/x")
except httpx.ConnectTimeout:
    pass
check(v3[0].startswith("http://outro"), "outro host ainda tenta http primeiro")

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
