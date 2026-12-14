"""Download .zip de uma tarefa: sai enquanto e montado (sem copia temporaria),
zip valido com todos os arquivos, e no maximo ZIP_SIMULTANEOS ao mesmo tempo."""
import io
import os
import uuid
import zipfile

from fastapi.testclient import TestClient

from app import config, routers, storage
from app.database import SessionLocal, init_db
from app.main import app
from app.models import Documento, DownloadStatus, JobStatus, ScrapingJob, Secretaria

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


init_db()
SIGLA = f"Z{uuid.uuid4().hex[:6]}".upper()
grande = os.urandom(3 * 1024 * 1024 + 123)  # varias partes de 1 MB
arquivos = {
    f"{SIGLA}/2025/edital.pdf": b"%PDF-1.4 edital",
    f"{SIGLA}/2025/grande.pdf": b"%PDF-" + grande,
    f"{SIGLA}/dados/planilha.csv": ("a,b\n" + "1,ç\n" * 5000).encode("utf-8"),
}
for key, dados in arquivos.items():
    storage.salvar_bytes(dados, key)

with SessionLocal() as s:
    sec = Secretaria(sigla=SIGLA, url_base="https://zip.exemplo.invalid/")
    s.add(sec)
    s.flush()
    job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.COMPLETED)
    vazio = ScrapingJob(secretaria_id=sec.id, status=JobStatus.COMPLETED)
    s.add_all([job, vazio])
    s.flush()
    for key in list(arquivos) + [f"{SIGLA}/2025/sumiu.pdf"]:
        s.add(Documento(secretaria_id=sec.id, job_id=job.id, url_origem=f"https://zip.exemplo.invalid/{key}",
                        minio_path=f"raw-docs/{key}", status_download=DownloadStatus.SUCCESS))
    s.commit()
    JOB, VAZIO = job.id, vazio.id

cli = TestClient(app, base_url="http://localhost:8000")

r = cli.get(f"/api/v1/jobs/{JOB}/download")
check(r.status_code == 200 and r.headers["content-type"] == "application/zip"
      and "tarefa-" in r.headers.get("content-disposition", ""), f"download do zip: {r.status_code} {dict(r.headers)}")
corpo = r.content
# o TestClient junta a resposta inteira; o corpo em si sai em partes de ate 1 MB
routers._ZIPS.acquire()
partes = list(routers._ZipEmPartes(list(arquivos)))
check(len(partes) > 3 and max(map(len, partes)) < 2 * 1024 * 1024 and b"".join(partes) == corpo,
      f"o zip sai em partes enquanto e montado ({len(partes)} partes, maior {max(map(len, partes))} bytes)")
zf = zipfile.ZipFile(io.BytesIO(corpo))
check(zf.testzip() is None, "zip valido (CRC de todos os arquivos confere)")
check(sorted(zf.namelist()) == sorted(arquivos), f"todos os arquivos, arquivo sumido fica de fora: {zf.namelist()}")
check(all(zf.read(k) == v for k, v in arquivos.items()), "conteudo igual ao guardado")
tipos = {i.filename: i.compress_type for i in zf.infolist()}
check(tipos[f"{SIGLA}/dados/planilha.csv"] == zipfile.ZIP_DEFLATED and tipos[f"{SIGLA}/2025/grande.pdf"] == zipfile.ZIP_STORED,
      "CSV comprimido, PDF guardado como esta")

r = cli.get(f"/api/v1/jobs/{VAZIO}/download")
check(r.status_code == 404, f"tarefa sem arquivos: 404 ({r.status_code})")

# limite de zips ao mesmo tempo
ocupadas = 0
while routers._ZIPS.acquire(blocking=False):
    ocupadas += 1
check(ocupadas == config.ZIP_SIMULTANEOS, f"vagas livres de novo depois do download ({ocupadas})")
r = cli.get(f"/api/v1/jobs/{JOB}/download")
check(r.status_code == 429 and r.headers.get("retry-after") == "60", f"todas as vagas ocupadas: 429 ({r.status_code})")
for _ in range(ocupadas):
    routers._ZIPS.release()

# navegador que desiste no meio, ou envio que nem comeca: a vaga volta
routers._ZIPS.acquire()
corpo_zip = routers._ZipEmPartes(list(arquivos))
it = iter(corpo_zip)
next(it)
del it, corpo_zip
routers._ZIPS.acquire()
del_sem_comecar = routers._ZipEmPartes(list(arquivos))
del del_sem_comecar
livres = 0
while routers._ZIPS.acquire(blocking=False):
    livres += 1
check(livres == config.ZIP_SIMULTANEOS, f"desistiu no meio / nem comecou: vaga devolvida ({livres})")
for _ in range(livres):
    routers._ZIPS.release()

raise SystemExit(1 if falhas else 0)
