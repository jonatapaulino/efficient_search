"""Anexos dos datasets (editais, termos...): tipo pelo conteudo, nomes que nao
se sobrepoem, migracao do nome antigo, falhas contadas (nao somem no log); e o
"sem dados" de periodo recente refeito sem 'recoletar'."""
import io
import os
import uuid
import zipfile
from datetime import datetime, timezone

import httpx
from sqlalchemy import update

from app import config, storage, tasks, transparencia
from app.database import SessionLocal, init_db
from app.models import Documento, DownloadStatus, JobPending, JobStatus, ScrapingJob

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


init_db()
transparencia.orgao_slug = lambda nome, *a, **k: str(nome).upper()  # sem consultar a API de orgaos


# ---------- site falso (sem rede): cada caminho devolve um tipo de resposta ----------
def _zipado(arquivos: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for nome, conteudo in arquivos.items():
            z.writestr(nome, conteudo)
    return b.getvalue()


PDF = b"%PDF-1.7 edital " + b"x" * 200
RESPOSTAS = {
    "/pdf": (200, PDF, "application/pdf"),
    "/pdf2": (200, b"%PDF-1.7 ata " + b"y" * 50, "application/octet-stream"),
    "/docx": (200, _zipado({"[Content_Types].xml": "<Types/>", "word/document.xml": "<w:document/>"}), "application/zip"),
    "/zip": (200, _zipado({"planta.dwg": "x" * 100}), "application/zip"),
    "/html": (200, b"<!DOCTYPE html><html><body>Erro interno</body></html>", "text/html; charset=utf-8"),
    "/json": (200, b'{"message": "erro interno"}', "application/json"),
    "/vazio": (200, b"", "application/pdf"),
    "/sumiu": (404, b"nao encontrado", "text/plain"),
    "/proibido": (403, b"acesso negado", "text/plain"),
    "/erro": (500, b"erro", "text/plain"),
    "/grande": (200, b"%PDF-" + b"z" * 5000, "application/pdf"),
    "/txt": (200, b"texto simples sem marca de tipo", "text/plain"),
}
chamadas = []


def _responde(req: httpx.Request) -> httpx.Response:
    chamadas.append(req.url.path)
    if req.url.path == "/grande_sem_tamanho":  # em partes, sem Content-Length
        return httpx.Response(200, content=iter([b"%PDF-"] + [b"z" * 500] * 10))
    code, corpo, tipo = RESPOSTAS[req.url.path]
    return httpx.Response(code, content=corpo, headers={"content-type": tipo})


tasks.http_client.new_client = lambda **kw: httpx.Client(transport=httpx.MockTransport(_responde))

DS, ORG = "anexos_t", "SEDUC"


def anexo(path, nome, sub="proc-1", **kw):
    return {"url": f"https://anexos.exemplo.gov.br{path}", "orgao": ORG, "sub": sub, "nome": nome, **kw}


def pasta(sub="proc-1"):
    return f"{ORG}/{DS}/documentos/{sub}"


existe = storage.existe

# ---------- 1. tipo pelo conteudo ----------
r = tasks._baixa_anexo(DS, anexo("/pdf", "11-Edital"))
check(r == "novo" and existe(f"{pasta()}/11-Edital.pdf"), "titulo sem extensao: grava com a do conteudo (.pdf)")
chamadas.clear()
r = tasks._baixa_anexo(DS, anexo("/pdf", "11-Edital"))
check(r == "existe" and not chamadas, "ja baixado (com a extensao somada): nem vai ao site")
r = tasks._baixa_anexo(DS, anexo("/docx", "12-Termo"))
check(r == "novo" and existe(f"{pasta()}/12-Termo.docx"), "Word (ZIP por dentro) vira .docx")
r = tasks._baixa_anexo(DS, anexo("/zip", "13-Projeto.pdf"))
check(r == "novo" and existe(f"{pasta()}/13-Projeto.pdf.zip"), "titulo diz .pdf mas e ZIP: soma .zip")
r = tasks._baixa_anexo(DS, anexo("/pdf2", "14-Ata.PDF"))
check(r == "novo" and existe(f"{pasta()}/14-Ata.PDF"), "extensao certa no titulo (maiuscula) fica como esta")
r = tasks._baixa_anexo(DS, anexo("/txt", "15-Leia"))
check(r == "novo" and existe(f"{pasta()}/15-Leia.bin"), "tipo desconhecido e sem extensao: .bin")

# ---------- 2. o que nao e o arquivo vira falha (antes: sumia em silencio) ----------
for path, trecho in (("/html", "página"), ("/json", "página"), ("/vazio", "vazio"), ("/proibido", "HTTP 403")):
    try:
        tasks._baixa_anexo(DS, anexo(path, f"20-{path[1:]}"))
        ok = False
    except tasks._AnexoInvalido as exc:
        ok = trecho in str(exc)
    check(ok, f"{path}: falha com o motivo ({trecho})")
check(not any(n.startswith("20-") for n in os.listdir(storage.caminho(pasta()))), "nada gravado das respostas invalidas")
check(tasks._baixa_anexo(DS, anexo("/sumiu", "21-Retirado")) == "sumiu", "404: retirado do site (nao e falha)")
try:
    tasks._baixa_anexo(DS, anexo("/erro", "22-Erro"))
    ok = False
except httpx.HTTPStatusError:
    ok = True
check(ok, "HTTP 500 sobe como erro passageiro (tenta de novo)")
limite, config.ARQUIVO_MAX_BYTES = config.ARQUIVO_MAX_BYTES, 1000
for path in ("/grande", "/grande_sem_tamanho"):
    try:
        tasks._baixa_anexo(DS, anexo(path, "23-Grande"))
        ok = False
    except tasks._AnexoInvalido as exc:
        ok = "limite" in str(exc)
    check(ok, f"{path}: acima do teto (ARQUIVO_MAX_BYTES) vira falha, sem ler tudo para a memoria")
config.ARQUIVO_MAX_BYTES = limite
check(not any(n.startswith("23-") for n in os.listdir(storage.caminho(pasta()))), "nada gravado do arquivo grande")

# ---------- 3. mesmo conteudo duas vezes na pasta do processo ----------
seen = {}
r1 = tasks._baixa_anexo(DS, anexo("/pdf", "30-Termo", sub="proc-2"), seen)
r2 = tasks._baixa_anexo(DS, anexo("/pdf", "31-Plano", sub="proc-2"), seen)
check(r1 == "novo" and r2 == "duplicado" and not existe(f"{pasta('proc-2')}/31-Plano.pdf"),
      "termo e plano apontando pro mesmo arquivo: guarda um so")

# ---------- 4. nome antigo (versoes anteriores gravavam pelo titulo) ----------
storage.salvar_bytes(PDF, f"{pasta('proc-3')}/Edital.pdf")
r = tasks._baixa_anexo(DS, anexo("/pdf", "40-Edital.pdf", sub="proc-3", nome_antigo="Edital.pdf"))
check(r == "migrado" and existe(f"{pasta('proc-3')}/40-Edital.pdf") and not existe(f"{pasta('proc-3')}/Edital.pdf"),
      "mesmo conteudo do nome antigo: renomeia (sem guardar 2 copias)")
storage.salvar_bytes(b"%PDF-1.0 edital de outro processo", f"{pasta('proc-4')}/Edital.pdf")
r = tasks._baixa_anexo(DS, anexo("/pdf", "41-Edital.pdf", sub="proc-4", nome_antigo="Edital.pdf"))
check(r == "novo" and existe(f"{pasta('proc-4')}/Edital.pdf") and existe(f"{pasta('proc-4')}/41-Edital.pdf"),
      "nome antigo com outro conteudo (a colisao de antes): os dois ficam")
storage.salvar_bytes(PDF, f"{ORG}/{DS}/documentos/123/2024/Edital.pdf")  # titulo com '/' virava pasta
r = tasks._baixa_anexo(DS, anexo("/pdf", "42-Edital.pdf", sub="123_2024", nome_antigo="Edital.pdf",
                                 sub_antigo="123/2024"))
check(r == "migrado" and existe(f"{pasta('123_2024')}/42-Edital.pdf"), "pasta antiga (sub_antigo) tambem migra")

# ---------- 5. unidade do dataset: falhas dos anexos aparecem e sao refeitas ----------
estado = {"docs": []}
transparencia.DATASETS[DS] = transparencia.DatasetSpec(
    DS, "mes", lambda: [], lambda a, m: [], lambda r, s: iter([{"n": 1}]),
    iter_docs=lambda r, s: iter(estado["docs"]))
with SessionLocal() as s:
    TSEC = tasks.get_or_create_transparencia(s).id


def unidade():
    with SessionLocal() as s:
        j = ScrapingJob(secretaria_id=TSEC, status=JobStatus.RUNNING, tipo=DS)
        s.add(j)
        s.flush()
        s.add(JobPending(job_id=j.id, pending=1))
        d = Documento(secretaria_id=TSEC, job_id=j.id, status_download=DownloadStatus.PENDING,
                      url_origem=f"transparencia://{DS}/2025/01/{uuid.uuid4().hex[:6]}")
        s.add(d)
        s.commit()
        return j.id, d.id


estado["docs"] = [
    anexo("/pdf2", "50-Ok", sub="proc-5"),
    {"falha": "PNCP compra 1/2025: lista de anexos indisponivel"},
    anexo("/erro", "51-Erro", sub="proc-5"),
    anexo("/sumiu", "52-Sumiu", sub="proc-5"),
]
jid, did = unidade()
pl = {"dataset": DS, "job_id": str(jid), "documento_id": str(did), "recorte": {"ano": 2025, "mes": 1}, "orgao": ORG}
tasks.fetch_dataset_mes.run(dict(pl))
with SessionLocal() as s:
    d, p = s.get(Documento, did), s.get(JobPending, jid).pending
check(d.status_download == DownloadStatus.SUCCESS and "2 documento(s) anexo(s)" in (d.erro or "")
      and "lista de anexos" in d.erro and d.minio_path and p == 0 and d.anexos_pendentes is True,
      f"planilha gravada: unidade SUCCESS (entra no zip e no aviso), motivo dos anexos e pendencia marcada: {d.erro!r}")
check(existe(f"{pasta('proc-5')}/50-Ok.pdf"), "o anexo bom foi gravado")

# refazer (o site voltou): baixa so o que faltou e a unidade fecha como sucesso
RESPOSTAS["/erro"] = (200, PDF + b" corrigido", "application/pdf")
estado["docs"] = estado["docs"][:1] + estado["docs"][2:]
with SessionLocal() as s:
    s.get(Documento, did).status_download = DownloadStatus.PENDING
    s.get(JobPending, jid).pending = 1
    s.get(ScrapingJob, jid).status = JobStatus.RUNNING
    s.commit()
chamadas.clear()
tasks.fetch_dataset_mes.run(dict(pl))
with SessionLocal() as s:
    d = s.get(Documento, did)
check(d.status_download == DownloadStatus.SUCCESS and d.erro is None and existe(f"{pasta('proc-5')}/51-Erro.pdf")
      and "/pdf2" not in chamadas and d.anexos_pendentes is None,
      "refazer: baixa so o que faltou e fecha como sucesso, sem pendencia")

# so falha definitiva (acesso negado): SUCCESS com o motivo, sem pendencia (refazer nao adianta)
estado["docs"] = [anexo("/pdf2", "60-Ok", sub="proc-6"), anexo("/proibido", "61-Proibido", sub="proc-6"),
                  {"falha": "PNCP compra 2/2025: anexo sem sequencialDocumento na lista", "definitiva": True}]
jid6, did6 = unidade()
tasks.fetch_dataset_mes.run({**pl, "job_id": str(jid6), "documento_id": str(did6)})
with SessionLocal() as s:
    d = s.get(Documento, did6)
check(d.status_download == DownloadStatus.SUCCESS and d.anexos_pendentes is False
      and "HTTP 403" in (d.erro or "") and "sequencialDocumento" in d.erro,
      f"so falhas definitivas (403, lista sem sequencial): SUCCESS com o motivo e sem pendencia: {d.erro!r}")

# ---------- 6. "sem dados" recente e refeito sem 'recoletar' (A2) ----------
hoje = datetime(2026, 12, 14, tzinfo=timezone.utc)
for rec, esperado, msg in (
    ({"ano": 2026, "mes": 9}, True, "setembro (ate 3 meses antes do mes atual) e recente"),
    ({"ano": 2026, "mes": 8}, False, "agosto ja nao"),
    ({"ano": 2026}, True, "ano corrente"),
    ({"ano": 2025}, False, "ano passado inteiro"),
    ({"ano": 2026, "mes": 13}, True, "13o salario do ano corrente"),
    ({}, True, "retrato sem periodo: sempre"),
    ({"ano_ini": 2020, "mes_ini": 1, "ano_fim": 2026, "mes_fim": 12}, True, "intervalo que chega ao presente"),
):
    check(tasks._recorte_recente(rec, hoje) is esperado, f"_recorte_recente: {msg}")

agora = datetime.now(timezone.utc)
recente = {"ano": agora.year, "mes": agora.month}
antigo = {"ano": agora.year - 2, "mes": agora.month}
transparencia.DATASETS["mensal_t"] = transparencia.DatasetSpec(
    "mensal_t", "mes", lambda: [recente, antigo], lambda a, m: [], lambda r, s: iter([]))
enfileirados = []
tasks.fetch_dataset_mes.apply_async = lambda args, task_id=None, **kw: enfileirados.append(
    (args[0]["recorte"], args[0]["orgao"]))


def roda_dataset(force):
    with SessionLocal() as s:
        j = ScrapingJob(secretaria_id=TSEC, status=JobStatus.RUNNING, tipo="mensal_t")
        s.add(j)
        s.flush()
        s.add(JobPending(job_id=j.id, pending=1))
        s.commit()
        jid = j.id
    enfileirados.clear()
    tasks.discover_dataset.run({"job_id": str(jid), "secretaria_id": str(TSEC), "dataset": "mensal_t",
                                "ano_ini": antigo["ano"], "mes_ini": antigo["mes"], "ano_fim": recente["ano"],
                                "mes_fim": recente["mes"], "orgaos": ["SESPA"], "force": force})
    return sorted(r["ano"] for r, _ in enfileirados)


with SessionLocal() as s:
    jx, _ = unidade()
    for rec in (recente, antigo):
        s.add(Documento(secretaria_id=TSEC, job_id=jx, status_download=DownloadStatus.SEM_DADOS,
                        url_origem=transparencia.synthetic_url("mensal_t", rec, "SESPA")))
    s.commit()
check(roda_dataset(False) == [recente["ano"]], "sem recoletar: refaz o 'sem dados' do mes recente, nao o antigo")
check(roda_dataset(True) == [antigo["ano"]],
      "com recoletar: o mes recente ainda em andamento na tarefa anterior nao e reassumido (contaria 2x)")
with SessionLocal() as s:  # as tarefas anteriores terminam sem dados
    s.execute(update(Documento).where(Documento.url_origem.like("transparencia://mensal_t/%"))
              .values(status_download=DownloadStatus.SEM_DADOS))
    s.commit()
check(roda_dataset(True) == sorted([recente["ano"], antigo["ano"]]), "com recoletar: refaz os dois")
with SessionLocal() as s:  # planilhas gravadas; o mes antigo ficou com anexos pendentes
    for rec, pend in ((recente, None), (antigo, True)):
        s.execute(update(Documento).where(Documento.url_origem == transparencia.synthetic_url("mensal_t", rec, "SESPA"))
                  .values(status_download=DownloadStatus.SUCCESS, anexos_pendentes=pend,
                          erro="1 documento(s) anexo(s) não baixado(s): x" if pend else None))
    s.commit()
check(roda_dataset(False) == [antigo["ano"]],
      "sem recoletar: refaz a unidade SUCCESS com anexos pendentes (e nao a completa)")
with SessionLocal() as s:
    s.execute(update(Documento).where(Documento.url_origem.like("transparencia://mensal_t/%"))
              .values(status_download=DownloadStatus.SUCCESS, anexos_pendentes=False))
    s.commit()
check(roda_dataset(False) == [], "anexos com falha so definitiva (pendentes=False): nao refaz sozinho")

print("\nRESULTADO:", "tudo OK" if falhas == 0 else f"{falhas} falha(s)")
raise SystemExit(1 if falhas else 0)
