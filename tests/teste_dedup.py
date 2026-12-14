"""Re-download e deduplicacao: o arquivo de um documento usado por outro
(copia identica) nao e sobrescrito quando o conteudo muda, e o hash acompanha
o conteudo atual do documento."""
import hashlib
import uuid

from sqlalchemy import update

from app import config, storage, tasks
from app.database import SessionLocal, init_db
from app.models import Documento, DownloadStatus, JobPending, JobStatus, ScrapingJob, Secretaria

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


init_db()
config.DOWNLOAD_DELAY_SECONDS = 0
CONTEUDO: dict[str, bytes] = {}


def baixa_falso(client, url, tmp):
    dados = CONTEUDO[url]
    tmp.write(dados)
    return len(dados), dados[:5], False, hashlib.sha256(dados)


tasks._stream_https_se_preciso = baixa_falso
tasks._ja_guardado = lambda *a, **k: False


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def pdf(texto: str) -> bytes:
    return b"%PDF-1.4 " + texto.encode()


SIGLA = f"D{uuid.uuid4().hex[:6]}".upper()
BASE = "https://dedup.exemplo.invalid"
with SessionLocal() as s:
    sec = Secretaria(sigla=SIGLA, url_base=BASE + "/")
    s.add(sec)
    s.flush()
    job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING)
    s.add(job)
    s.flush()
    s.add(JobPending(job_id=job.id, pending=50))
    s.commit()
    SEC, JOB = sec.id, job.id


def guardado(url: str, dados: bytes, caminho: str | None = None, com_hash: bool = True) -> uuid.UUID:
    """Documento ja baixado: arquivo na pasta + linha no banco."""
    caminho = caminho or tasks._minio_path(SIGLA, url)
    if com_hash:
        storage.salvar_bytes(dados, storage.chave(caminho))
    with SessionLocal() as s:
        d = Documento(secretaria_id=SEC, job_id=JOB, url_origem=url, minio_path=caminho,
                      hash_sha256=sha(dados) if com_hash else None, tamanho_bytes=len(dados),
                      status_download=DownloadStatus.SUCCESS)
        s.add(d)
        s.commit()
        return d.id


def rebaixa(doc_id: uuid.UUID, url: str, dados: bytes) -> Documento:
    CONTEUDO[url] = dados
    with SessionLocal() as s:
        s.execute(update(Documento).where(Documento.id == doc_id).values(status_download=DownloadStatus.PENDING))
        s.commit()
    tasks.download_document.run({"url": url, "job_id": str(JOB), "documento_id": str(doc_id)})
    with SessionLocal() as s:
        return s.get(Documento, doc_id)


def conteudo(caminho: str) -> bytes:
    with storage.abrir(storage.chave(caminho)) as f:
        return f.read()


# ---------- 1. arquivo mudou e outro documento usa o mesmo arquivo ----------
X1, X2 = pdf("versao 1"), pdf("versao 2")
uA, uB = f"{BASE}/2024/edital.pdf", f"{BASE}/2024/edital-copia.pdf"
A = guardado(uA, X1)
P_A = tasks._minio_path(SIGLA, uA)
B = guardado(uB, X1, caminho=P_A, com_hash=False)  # copia identica deduplicada
a = rebaixa(A, uA, X2)
with SessionLocal() as s:
    b = s.get(Documento, B)
check(a.status_download == DownloadStatus.SUCCESS and a.minio_path == tasks._caminho_com_versao(P_A, sha(X2))
      and conteudo(a.minio_path) == X2, f"conteudo novo vai para um caminho proprio: {a.minio_path}")
check(b.minio_path == P_A and conteudo(P_A) == X1,
      "o arquivo que a copia deduplicada usa nao foi sobrescrito (continua a versao 1)")
check(a.hash_sha256 == sha(X2), "hash do documento = conteudo atual")

# ---------- 2. conteudo novo igual ao de outro documento: vira copia, sem o hash antigo ----------
X3 = pdf("conteudo do C")
uC = f"{BASE}/2024/outro.pdf"
C = guardado(uC, X3)
a = rebaixa(A, uA, X3)
with SessionLocal() as s:
    c = s.get(Documento, C)
check(a.minio_path == c.minio_path and a.hash_sha256 is None,
      f"agora igual ao C: aponta para o arquivo dele e larga o hash antigo ({a.hash_sha256})")
# um documento novo com a versao 2 (o hash que A tinha) nao pode ser apontado para o arquivo do C
uD = f"{BASE}/2024/edital-v2.pdf"
with SessionLocal() as s:
    d = Documento(secretaria_id=SEC, job_id=JOB, url_origem=uD, status_download=DownloadStatus.PENDING)
    s.add(d)
    s.commit()
    D = d.id
d = rebaixa(D, uD, X2)
check(d.status_download == DownloadStatus.SUCCESS and conteudo(d.minio_path) == X2,
      f"documento novo com o conteudo antigo de A recebe o arquivo certo ({d.minio_path})")

# ---------- 3. mesmo conteudo de novo: nada de caminho com versao ----------
X5 = pdf("igual")
uE, uF = f"{BASE}/2024/fixo.pdf", f"{BASE}/2024/fixo-copia.pdf"
E = guardado(uE, X5)
P_E = tasks._minio_path(SIGLA, uE)
guardado(uF, X5, caminho=P_E, com_hash=False)
e = rebaixa(E, uE, X5)
check(e.minio_path == P_E and e.hash_sha256 == sha(X5) and conteudo(P_E) == X5,
      "re-download com o mesmo conteudo mantem o caminho e o hash")

# ---------- 4. arquivo so deste documento: muda no mesmo caminho ----------
X6, X7 = pdf("so meu v1"), pdf("so meu v2")
uG = f"{BASE}/2024/so-meu.pdf"
G = guardado(uG, X6)
g = rebaixa(G, uG, X7)
check(g.minio_path == tasks._minio_path(SIGLA, uG) and conteudo(g.minio_path) == X7 and g.hash_sha256 == sha(X7),
      "arquivo usado so por este documento e atualizado no mesmo caminho")

raise SystemExit(1 if falhas else 0)
