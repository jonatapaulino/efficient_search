"""Tarefa concluida nao pode aparecer em 99%: o 'encontrado' que nao virou documento
(ja existia em outra tarefa) nao conta como trabalho faltando."""
from datetime import datetime, timezone

from app import routers
from app.database import SessionLocal, init_db
from app.models import Documento, DownloadStatus, JobStatus, ScrapingJob, Secretaria

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


init_db()
with SessionLocal() as s:
    sec = Secretaria(sigla="BARRA_T", url_base="https://x.pa.gov.br")
    s.add(sec)
    s.flush()
    fim = ScrapingJob(secretaria_id=sec.id, status=JobStatus.COMPLETED, tipo="bens_moveis", total_pdfs_encontrados=3,
                      completed_at=datetime.now(timezone.utc))
    andando = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING, tipo="bens_moveis", total_pdfs_encontrados=3)
    s.add_all([fim, andando])
    s.flush()
    for i, (job, st) in enumerate([(fim, DownloadStatus.SUCCESS), (fim, DownloadStatus.SEM_DADOS),
                                   (andando, DownloadStatus.SUCCESS), (andando, DownloadStatus.PENDING)]):
        s.add(Documento(secretaria_id=sec.id, job_id=job.id, status_download=st,
                        url_origem=f"transparencia://bens_moveis/2026/0{i + 1}/ORGAO"))
    s.commit()
    fim_id, andando_id = str(fim.id), str(andando.id)

with SessionLocal() as s:
    por_id = {t["job_id"]: t for t in routers.progresso_tarefas(s)["tarefas"]}
a, b = por_id[fim_id], por_id[andando_id]
check(a["percentual"] == 100 and a["concluidos"] == 2 and a["total"] == 2,
      f"concluida: 2 de 2 = 100% (achou 3, um ja existia): {a['percentual']}% {a['concluidos']}/{a['total']}")
check(b["percentual"] < 100 and b["total"] == 3, f"em andamento com pendente continua abaixo de 100: {b['percentual']}%")

raise SystemExit(1 if falhas else 0)
