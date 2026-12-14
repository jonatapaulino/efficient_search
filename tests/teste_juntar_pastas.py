"""juntar_pastas: o banco nunca fica apontando para um arquivo que nao existe —
banco primeiro, arquivo depois, com desfazer se o arquivo nao sair do lugar, e
uma queda no meio se resolve rodando de novo."""
import uuid

from app import config, juntar_pastas, storage
from app.database import SessionLocal, init_db
from app.models import Documento, DownloadStatus, JobStatus, ScrapingJob, Secretaria

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


init_db()
SUF = uuid.uuid4().hex[:6].upper()
with SessionLocal() as s:
    sec = Secretaria(sigla=f"J{SUF}", url_base="https://juntar.exemplo.invalid/")
    s.add(sec)
    s.flush()
    job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.COMPLETED)
    s.add(job)
    s.commit()
    SEC, JOB = sec.id, job.id


def doc(key: str) -> uuid.UUID:
    with SessionLocal() as s:
        d = Documento(secretaria_id=SEC, job_id=JOB, url_origem=f"transparencia://{uuid.uuid4()}",
                      minio_path=f"{config.MINIO_BUCKET}/{key}", status_download=DownloadStatus.SUCCESS)
        s.add(d)
        s.commit()
        return d.id


def caminho_de(doc_id) -> str:
    with SessionLocal() as s:
        return storage.chave(s.get(Documento, doc_id).minio_path)


ANT, NOVO = f"ANTIGO_{SUF}", f"NOVO-{SUF}"

# 1. move: arquivo e banco no destino
storage.salvar_bytes(b"conteudo 1", f"{ANT}/2024/a.csv")
d1 = doc(f"{ANT}/2024/a.csv")
juntar_pastas._aplica(f"{ANT}/2024/a.csv", f"{NOVO}/2024/a.csv", mover=True)
check(caminho_de(d1) == f"{NOVO}/2024/a.csv" and storage.existe(f"{NOVO}/2024/a.csv")
      and not storage.existe(f"{ANT}/2024/a.csv"), "movido: arquivo e banco no nome novo")

# 2. o arquivo nao sai do lugar: o banco volta a apontar para ele
storage.salvar_bytes(b"conteudo 2", f"{ANT}/2024/b.csv")
d2 = doc(f"{ANT}/2024/b.csv")
mover_real = storage.mover


def mover_falha(de, para):
    raise PermissionError(13, "sem permissao")


storage.mover = mover_falha
try:
    juntar_pastas._aplica(f"{ANT}/2024/b.csv", f"{NOVO}/2024/b.csv", mover=True)
    erro = None
except OSError as e:
    erro = e
finally:
    storage.mover = mover_real
check(erro is not None and caminho_de(d2) == f"{ANT}/2024/b.csv" and storage.existe(f"{ANT}/2024/b.csv"),
      "falha ao mover: o banco continua apontando para o arquivo onde ele esta")

# 3. queda entre o banco e o arquivo: rodar de novo termina o servico
storage.salvar_bytes(b"conteudo 3", f"{ANT}/2024/c.csv")
d3 = doc(f"{ANT}/2024/c.csv")


def mover_cai(de, para):
    raise KeyboardInterrupt  # o processo morre no meio (nada desfaz)


storage.mover = mover_cai
try:
    juntar_pastas._aplica(f"{ANT}/2024/c.csv", f"{NOVO}/2024/c.csv", mover=True)
except KeyboardInterrupt:
    pass
finally:
    storage.mover = mover_real
check(caminho_de(d3) == f"{NOVO}/2024/c.csv" and storage.existe(f"{ANT}/2024/c.csv"),
      "caiu no meio: banco no nome novo, arquivo ainda no antigo (a listagem acha de novo)")
juntar_pastas._aplica(f"{ANT}/2024/c.csv", f"{NOVO}/2024/c.csv", mover=True)
check(caminho_de(d3) == f"{NOVO}/2024/c.csv" and storage.existe(f"{NOVO}/2024/c.csv")
      and not storage.existe(f"{ANT}/2024/c.csv"), "segunda rodada: tudo no nome novo")

# 4. destino identico ja existe: banco no destino e a copia antiga removida
storage.salvar_bytes(b"igual", f"{ANT}/2024/d.csv")
storage.salvar_bytes(b"igual", f"{NOVO}/2024/d.csv")
d4 = doc(f"{ANT}/2024/d.csv")
juntar_pastas._aplica(f"{ANT}/2024/d.csv", f"{NOVO}/2024/d.csv", mover=False)
check(caminho_de(d4) == f"{NOVO}/2024/d.csv" and not storage.existe(f"{ANT}/2024/d.csv"),
      "identico: banco no destino, copia antiga removida")

raise SystemExit(1 if falhas else 0)
