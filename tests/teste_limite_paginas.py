"""Coleta generica paginada: parar no limite de paginas com a ultima cheia
gera um aviso (o site pode ter mais) que aparece no painel — antes parava
calada, e com o padrao de 1 pagina a fonte trazia so a 1a."""
import json
import uuid

from app import coleta, config, routers, tasks
from app.database import SessionLocal, init_db
from app.models import JobPending, JobStatus, ScrapingJob, Secretaria

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


PAGINAS: dict[int, list[dict]] = {}
pedidas: list[str] = []


def pagina_falsa(cfg, url):
    pedidas.append(url)
    n = int(url.rsplit("=", 1)[1])
    return PAGINAS.get(n, [])


coleta._pagina = pagina_falsa


def avisos_de(url: str, max_paginas: int, paginas: dict) -> list[str]:
    PAGINAS.clear()
    PAGINAS.update(paginas)
    avisos: list[str] = []
    list(coleta.buscar_linhas(coleta.ColetaConfig(url=url, max_paginas=max_paginas), avisos=avisos))
    return avisos


def linhas(pag: int, n: int = 3) -> list[dict]:
    return [{"pagina": pag, "item": i} for i in range(n)]


U = "https://dados.exemplo.invalid/api?p={page}"
a = avisos_de(U, 1, {1: linhas(1), 2: linhas(2)})
check(len(a) == 1 and "limite de 1 página" in a[0], f"padrao de 1 pagina, a 1a cheia: aviso ({a})")
check(avisos_de(U, 3, {1: linhas(1), 2: linhas(2)}) == [], "acabou antes do limite (pagina vazia): sem aviso")
check(len(avisos_de(U, 2, {1: linhas(1), 2: linhas(2)})) == 1, "2 paginas cheias no limite de 2: aviso")
check(avisos_de(U, 5, {1: linhas(1), 2: linhas(1), 3: linhas(3)}) == [],
      "site que repete a ultima pagina: para sem aviso")
PAGINAS.clear()
PAGINAS.update({1: linhas(1)})
pedidas.clear()
lista = list(coleta.buscar_linhas(coleta.ColetaConfig(url="https://dados.exemplo.invalid/api?p=1", max_paginas=9),
                                  avisos=(sem := [])))
check(len(pedidas) == 1 and sem == [], "URL sem {page}: uma pagina so, sem aviso")
check(len(list(coleta.buscar_linhas(coleta.ColetaConfig(url=U, max_paginas=1)))) == 3,
      "sem lista de avisos (Testar/pre-visualizacao): funciona como antes")

# ---------- a tarefa grava o aviso e o painel mostra ----------
init_db()
config.DISCOVERY_DELAY_SECONDS = 0
SIGLA = f"PG{uuid.uuid4().hex[:6]}".upper()


def roda_coleta(max_paginas: int) -> tuple[ScrapingJob, dict]:
    with SessionLocal() as s:
        sec = Secretaria(sigla=f"{SIGLA}{max_paginas}", url_base="https://dados.exemplo.invalid/", tipo="coleta",
                         coleta_json=json.dumps({"url": U, "modo": "json", "max_paginas": max_paginas}))
        s.add(sec)
        s.flush()
        job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING, tipo="coleta")
        s.add(job)
        s.flush()
        s.add(JobPending(job_id=job.id, pending=1))
        s.commit()
        sec_id, job_id = sec.id, job.id
    PAGINAS.clear()
    # conteudo unico por rodada (o CSV identico a outro seria deduplicado)
    PAGINAS.update({1: [{"rodada": str(job_id), "i": i} for i in range(3)]})
    tasks.coletar_fonte.run({"job_id": str(job_id), "secretaria_id": str(sec_id)})
    with SessionLocal() as s:
        job = s.get(ScrapingJob, job_id)
        s.expunge(job)
        tarefa = next((t for t in routers.progresso_tarefas(s)["tarefas"] if t["job_id"] == str(job_id)), None)
    return job, tarefa or {}


job, tarefa = roda_coleta(1)
check(job.status == JobStatus.COMPLETED and "limite de 1 página" in (job.progresso_json or ""),
      f"job concluido com o aviso gravado ({job.status}, {job.progresso_json})")
check("atenção: parou no limite" in tarefa.get("texto", ""), f"painel mostra o aviso: {tarefa.get('texto')!r}")
job, tarefa = roda_coleta(5)
check(job.status == JobStatus.COMPLETED and not job.progresso_json, "terminou antes do limite: sem aviso no job")
check("atenção" not in tarefa.get("texto", "x atenção"), f"painel sem aviso: {tarefa.get('texto')!r}")

raise SystemExit(1 if falhas else 0)
