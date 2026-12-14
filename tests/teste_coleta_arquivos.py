"""Modo 'arquivos' da coleta: lista (JSON) -> downloads do Drive e do portal."""
import json

from sqlalchemy import select

from app import coleta, tasks
from app.database import SessionLocal, init_db
from app.models import Documento, JobPending, ScrapingJob, Secretaria

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


ID1 = "1MXRHDFEzSQ6NQWzQ0hLmegeFJFAHaPbu"
ID2 = "1PcE2CNmanjxqd0lLa8fWg4x_GPaljAs-"
SHEET = "1GEKYzM_sGBGO56B4QhoM7hGdTUTy0000"
LISTA = [
    {"id": 1, "nome": "LOA 2025", "link": f"https://drive.google.com/file/d/{ID1}/view?usp=sharing"},
    {"id": 2, "nome": "LDO 2025", "link": f"https://drive.google.com/file/d/{ID2}/view"},
    {"id": 2, "nome": "LDO repetida", "link": f"https://drive.google.com/file/d/{ID2}/view"},
    {"id": 3, "nome": "Planilha", "link": f"https://docs.google.com/spreadsheets/d/{SHEET}/edit"},
    {"id": 211, "nome": "Base legal", "link": ""},
    {"id": 212, "nome": "Base legal 2", "link": None},
    {"id": 4, "nome": "SEFA", "link": "http://antigo.sefa.pa.gov.br/index.php/x/1"},
    {"id": 5, "nome": "Pagina", "link": "https://outro.pa.gov.br/pagina"},
    {"nome": "sem id nem link", "link": ""},
]

urls = coleta.urls_de_arquivos(LISTA, "https://api.exemplo.pa.gov.br/documentos?pageNo={page}")
check(len(urls) == 5, f"5 arquivos (sem repetir, sem SEFA nem paginas): {len(urls)}")
check(any(ID1 in u and "download" in u for u in urls), "Drive vira link de download direto")
check(any("spreadsheets" in u and SHEET in u for u in urls), "planilha do Google entra")
check("https://api.exemplo.pa.gov.br/files/DOC-211" in urls, "sem link: arquivo do proprio portal")
check("https://api.exemplo.pa.gov.br/files/DOC-212" in urls, "link None tambem")
check(not any("sefa" in u or "outro.pa" in u for u in urls), "link de outro site fica de fora")
check(coleta.ColetaConfig(url="https://x.pa.gov.br/a", modo="arquivos").modo == "arquivos", "modo aceito na configuracao")

# --- a task: insere os documentos, enfileira e fecha o job quando a fila drena ---
init_db()
enfileirados = []
tasks.download_document.apply_async = lambda args, **kw: enfileirados.append(args[0]["url"])
coleta.buscar_linhas = lambda cfg, pausa=0, avisos=None: iter(LISTA)

with SessionLocal() as s:
    sec = Secretaria(sigla="LISTA_T", url_base="https://api.exemplo.pa.gov.br", tipo="coleta",
                     coleta_json=json.dumps({"url": "https://api.exemplo.pa.gov.br/d?p={page}", "modo": "arquivos"}))
    s.add(sec)
    s.flush()
    job = ScrapingJob(secretaria_id=sec.id, status="RUNNING", tipo="coleta")
    s.add(job)
    s.flush()
    s.add(JobPending(job_id=job.id, pending=1))
    s.commit()
    sec_id, job_id = sec.id, job.id

cfg = coleta.ColetaConfig(url="https://api.exemplo.pa.gov.br/d?p={page}", modo="arquivos")
tasks._coleta_de_arquivos(job_id, sec_id, "LISTA_T", cfg)
with SessionLocal() as s:
    docs = s.scalars(select(Documento).where(Documento.job_id == job_id)).all()
    pend = s.get(JobPending, job_id).pending
    enc = s.get(ScrapingJob, job_id).total_pdfs_encontrados
check(len(docs) == 5 and len(enfileirados) == 5, f"5 documentos criados e enfileirados ({len(docs)}/{len(enfileirados)})")
check(pend == 5 and enc == 5, f"pendencia = arquivos na fila ({pend}), encontrados {enc}")

# rodar de novo nao duplica nem enfileira o que ja existe
enfileirados.clear()
with SessionLocal() as s:
    j2 = ScrapingJob(secretaria_id=sec_id, status="RUNNING", tipo="coleta")
    s.add(j2)
    s.flush()
    s.add(JobPending(job_id=j2.id, pending=1))
    s.commit()
    j2_id = j2.id
tasks._coleta_de_arquivos(j2_id, sec_id, "LISTA_T", cfg)
with SessionLocal() as s:
    check(not enfileirados, "segunda rodada nao enfileira de novo")
    check(s.get(ScrapingJob, j2_id).status == "COMPLETED", "job sem novidade termina sozinho")
    check(s.get(ScrapingJob, j2_id).ja_existiam == 5, "conta os 5 que ja existiam (painel: '5 ja existiam')")
    check(s.get(ScrapingJob, job_id).ja_existiam == 0, "a 1a rodada nao tinha nada pre-existente")

raise SystemExit(1 if falhas else 0)
