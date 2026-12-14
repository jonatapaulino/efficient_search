"""Contador de jobs a prova de reentrega: unidades idempotentes, filhas com id
fixo, fila de erros, cancelamento no meio, reconciliador conservador, mensagem
venenosa e tarefas longas (limite de tempo com continuacao)."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func, select, update

from app import config, routers, tasks, transparencia
from app.database import SessionLocal, init_db
from app.models import (
    CrawledPage, DeadLetter, Documento, DownloadStatus, JobPending, JobStatus, ScrapingJob, Secretaria,
    TarefaReentrega, UnidadeFeita,
)

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


init_db()
FILAS_VAZIAS = {config.Q_DISCOVERY: 0, config.Q_DOWNLOAD: 0, config.Q_DEAD: 0}
tasks.broker.queue_depths = lambda: dict(FILAS_VAZIAS)
tasks.broker.send_to_dead = lambda payload, reason: False  # RabbitMQ fora: grava no banco

publicados = []  # (tarefa, task_id, payload) — sem broker, as publicacoes sao registradas


def _registra(nome):
    return lambda args, task_id=None, **kw: publicados.append((nome, task_id, args[0]))


for _nome in ("discover_page", "download_document", "fetch_dataset_mes", "discover_dataset", "coletar_fonte"):
    getattr(tasks, _nome).apply_async = _registra(_nome)
tasks.celery.send_task = lambda nome, args, task_id=None, **kw: publicados.append(
    (nome.rsplit(".", 1)[-1], task_id, args[0]))

BASE = "https://portal.exemplo.pa.gov.br"
with SessionLocal() as s:
    sec = Secretaria(sigla="UNID", url_base=BASE + "/", pdf_filtro="")
    s.add(sec)
    s.commit()
    SEC = sec.id


def novo_job(pending=1, tipo="crawl", **kw):
    with SessionLocal() as s:
        j = ScrapingJob(secretaria_id=SEC, status=JobStatus.RUNNING, tipo=tipo, **kw)
        s.add(j)
        s.flush()
        s.add(JobPending(job_id=j.id, pending=pending))
        s.commit()
        return j.id


def novo_doc(job_id, **kw):
    with SessionLocal() as s:
        d = Documento(secretaria_id=SEC, job_id=job_id, url_origem=kw.pop("url", f"{BASE}/{uuid.uuid4()}.pdf"),
                      status_download=kw.pop("status_download", DownloadStatus.PENDING), **kw)
        s.add(d)
        s.commit()
        return d.id


def pend(jid):
    with SessionLocal() as s:
        return s.get(JobPending, jid).pending


def job(jid):
    with SessionLocal() as s:
        return s.get(ScrapingJob, jid)


def doc(did):
    with SessionLocal() as s:
        return s.get(Documento, did)


# ---------- 1. desconto idempotente por unidade ----------
j = novo_job(pending=2)
with SessionLocal() as s:
    tasks.finish_task_unit(s, j, "u1")
    tasks.finish_task_unit(s, j, "u1")
check(pend(j) == 1, f"a mesma unidade descontada 2x conta uma vez (pending={pend(j)})")
with SessionLocal() as s:
    tasks.finish_task_unit(s, str(j), "u2")  # job_id como texto, como vem no payload
check(pend(j) == 0 and job(j).status == JobStatus.COMPLETED, "ultima unidade conclui o job")

# ---------- 2. reentrega da pagina: nao le de novo, republica as mesmas filhas ----------
buscas = []


def pagina(suf):
    return (f'<html><body><a href="/arq/contrato-{suf}-1.pdf">1</a> <a href="/arq/contrato-{suf}-2.pdf">2</a>'
            f'<a href="/arq/contrato-{suf}-1.pdf">1 de novo</a> <a href="/p-{suf}-a">a</a> '
            f'<a href="/p-{suf}-b">b</a></body></html>')


SUF = uuid.uuid4().hex[:8]
tasks.http_client.fetch_html = lambda url, force_render=False: buscas.append(url) or pagina(SUF)
tasks.spa_js.documentos_do_drive = lambda url, html: []

j = novo_job(pending=1)
payload = {"url": BASE + "/", "job_id": str(j), "secretaria_id": str(SEC), "depth": 0, "max_depth": 2,
           "force": False}
TID = "pagina-raiz-1"
publica_real = tasks._publica_filhos
tasks._publica_filhos = lambda *a, **k: None  # o worker "cai" entre gravar e publicar
r = tasks.discover_page.apply(args=[payload], task_id=TID)
tasks._publica_filhos = publica_real
with SessionLocal() as s:
    docs = s.scalars(select(Documento).where(Documento.job_id == j)).all()
    uf = s.get(UnidadeFeita, (j, TID))
    filhas = json.loads(uf.filhos) if uf and uf.filhos else []
check(r.successful(), f"1a entrega roda sem erro {r.traceback or ''}")
check(len(docs) == 2, f"PDF repetido na pagina conta uma vez ({len(docs)} documentos)")
check(pend(j) == 4, f"pendente = 2 PDFs + 2 paginas, a pagina lida ja descontada (pending={pend(j)})")
check(len(filhas) == 4 and not publicados, "filhas gravadas junto com o resultado, nada publicado (caiu)")

r = tasks.discover_page.apply(args=[payload], task_id=TID)  # a mensagem volta (acks_late)
esperado = sorted(
    [tasks._id_tarefa(j, "doc", d.id) for d in docs]
    + [tasks._id_tarefa(j, "pag", tasks._page_key(f"{BASE}/p-{SUF}-{x}")) for x in "ab"]
)
check(r.successful() and len(buscas) == 1, "reentrega nao busca a pagina de novo")
check(sorted(t for _, t, _ in publicados) == esperado, "reentrega publica as filhas, com ids fixos (job + item)")
check(pend(j) == 4, f"reentrega nao mexe no contador (pending={pend(j)})")
with SessionLocal() as s:
    check(s.get(UnidadeFeita, (j, TID)).filhos is None, "lista de filhas apagada depois de publicada")
publicados.clear()
tasks.discover_page.apply(args=[payload], task_id=TID)
check(not publicados and pend(j) == 4 and len(buscas) == 1, "3a entrega: nada a fazer")

# a filha que nao entra na fila e fechada na hora (o job nao espera por ela)
j = novo_job(pending=1)
SUF = uuid.uuid4().hex[:8]


def _recusa(args, task_id=None, **kw):
    raise ConnectionError("broker recusou")


tasks.download_document.apply_async = _recusa
tasks.discover_page.apply(args=[{**payload, "job_id": str(j)}], task_id="pagina-raiz-2")
tasks.download_document.apply_async = _registra("download_document")
with SessionLocal() as s:
    docs = s.scalars(select(Documento).where(Documento.job_id == j)).all()
check(all(d.status_download == DownloadStatus.FAILED and "fila" in (d.erro or "") for d in docs) and len(docs) == 2,
      "PDF que nao entrou na fila fica FAILED com o motivo")
check(pend(j) == 2, f"so as 2 paginas filhas continuam contando (pending={pend(j)})")
publicados.clear()

# ---------- 3. fila de erros: a mesma pagina morta duas vezes desconta uma ----------
j = novo_job(pending=2)
pl = {"url": f"{BASE}/x", "job_id": str(j), "secretaria_id": str(SEC), "depth": 1}
for _ in range(2):
    tasks.discover_page.on_failure(RuntimeError("site fora"), "pag-x", [pl], {}, None)
check(pend(j) == 1 and job(j).status == JobStatus.RUNNING, f"on_failure repetido desconta uma vez (pending={pend(j)})")

# reprocessar a fila de erros: a pagina volta a contar no job (desconta de novo ao terminar)
tasks._reenvia_morta("app.tasks.discover_page", pl)
check(pend(j) == 2 and publicados and publicados[-1][1], "reenvio da pagina conta de novo, com id novo")
publicados.clear()

# ---------- 4. a tarefa que abre o job morreu: job FAILED com o motivo ----------
j = novo_job(pending=1)
raiz = {"url": BASE + "/", "job_id": str(j), "secretaria_id": str(SEC), "depth": 0}
tasks.discover_page.on_failure(httpx.ConnectError("recusada"), "raiz-1", [raiz], {}, None)
check(job(j).status == JobStatus.FAILED, f"raiz morta, nada baixado -> FAILED ({job(j).status})")
with SessionLocal() as s:
    t = next(t for t in routers.progresso_tarefas(s)["tarefas"] if t["job_id"] == str(j))
check(t["texto"].startswith("falhou:") and "conectar" in t["texto"], f"painel mostra o motivo: {t['texto']!r}")

j = novo_job(pending=1)
novo_doc(j, status_download=DownloadStatus.SUCCESS)
tasks.discover_page.on_failure(httpx.ConnectError("recusada"), "raiz-2", [{**raiz, "job_id": str(j)}], {}, None)
check(job(j).status == JobStatus.COMPLETED, "raiz morta mas com arquivo baixado: continua concluido")

j = novo_job(pending=1, tipo="teste_ds")
tasks.discover_dataset.on_failure(RuntimeError("api fora"), "ds-1", [{"job_id": str(j), "dataset": "x"}], {}, None)
check(job(j).status == JobStatus.FAILED, "enumeracao do dataset morta -> FAILED")

# ---------- 5. cancelamento no meio ----------
j = novo_job(pending=1)
reservada = f"{BASE}/reservada-{uuid.uuid4().hex[:6]}"
with SessionLocal() as s:
    s.add(CrawledPage(url_hash=tasks._page_key(reservada), url=reservada, job_id=j))
    s.commit()
ja_baixado = novo_doc(j, minio_path="raw-docs/x.pdf")
refazendo = novo_doc(j, minio_path="raw-docs/y.csv", erro="Link quebrado (HTTP 404)")
com_anexos = novo_doc(j, minio_path="raw-docs/z.csv", erro="1 documento(s) anexo(s) não baixado(s)",
                      anexos_pendentes=True)
with SessionLocal() as s:
    routers.cancel_job(j, s)
with SessionLocal() as s:
    livres = s.scalar(select(func.count()).select_from(CrawledPage).where(CrawledPage.job_id == j))
check(job(j).status == JobStatus.CANCELLED and livres == 0, "cancelar libera as paginas reservadas pelo job")
check(doc(ja_baixado).status_download == DownloadStatus.SUCCESS
      and doc(refazendo).status_download == DownloadStatus.FAILED,
      "cancelar: ja baixado volta a SUCCESS; o que estava sendo refeito por falha volta a FAILED")
check(doc(com_anexos).status_download == DownloadStatus.SUCCESS,
      "cancelar: planilha com anexos pendentes (tem 'erro' mas era SUCCESS) volta a SUCCESS")

# a tarefa ja tinha passado da checagem de cancelamento quando o job foi cancelado
tasks._job_cancelado, cancelado_real = (lambda jid: False), tasks._job_cancelado
SUF = uuid.uuid4().hex[:8]
lidas_antes = len(buscas)
tasks.discover_page.apply(args=[{**payload, "job_id": str(j)}], task_id="corrida-1")
tasks._job_cancelado = cancelado_real
with SessionLocal() as s:
    n = s.scalar(select(func.count()).select_from(Documento).where(Documento.url_origem.contains(f"contrato-{SUF}")))
check(len(buscas) == lidas_antes + 1 and n == 0 and not publicados,
      f"tarefa em voo (leu a pagina) nao grava nada num job ja cancelado ({n} documentos)")

# ---------- 6. reconciliador conservador ----------
agora = datetime.now(timezone.utc)
j = novo_job(pending=3)
d_batimento = novo_doc(j, created_at=agora - timedelta(hours=48), atividade_em=agora - timedelta(minutes=10))
d_48 = novo_doc(j, created_at=agora - timedelta(hours=48))
d_100 = novo_doc(j, created_at=agora - timedelta(hours=100))
tasks.broker.queue_depths = lambda: {**FILAS_VAZIAS, config.Q_DOWNLOAD: 7}
tasks.reconcile_stalled()
check(doc(d_100).status_download == DownloadStatus.FAILED and doc(d_48).status_download == DownloadStatus.PENDING,
      "fila cheia: so o que passou do teto (72 h) e dado como perdido")
tasks.broker.queue_depths = lambda: dict(FILAS_VAZIAS)
tasks.reconcile_stalled()
check(doc(d_48).status_download == DownloadStatus.FAILED, "filas vazias: 48 h sem atividade -> perdido")
check(doc(d_batimento).status_download == DownloadStatus.PENDING and pend(j) == 1,
      f"documento com atividade recente (batimento) nao e morto (pending={pend(j)})")

velho = agora - timedelta(hours=48)
j_vivo = novo_job(pending=1, started_at=velho)  # contador com atividade agora (padrao)
j_parado = novo_job(pending=1, started_at=velho)
# coleta com o aviso de limite de paginas: o motivo da falha passa por cima;
# o progresso do Drive continua (o painel mostra a fase dele)
j_coleta = novo_job(pending=1, tipo="coleta", started_at=velho, progresso_json='{"aviso": "parou no limite"}')
j_drive = novo_job(pending=1, tipo="drive", started_at=velho, progresso_json='{"fase": "enviando", "feitos": 3}')
with SessionLocal() as s:
    s.execute(update(JobPending).where(JobPending.job_id.in_([j_parado, j_coleta, j_drive])).values(atividade_em=velho))
    s.commit()
tasks.reconcile_stalled()
check(job(j_vivo).status == JobStatus.RUNNING, "job antigo com unidade concluida ha pouco segue RUNNING")
check(job(j_parado).status == JobStatus.FAILED and "parou" in (job(j_parado).progresso_json or ""),
      "job antigo sem atividade nenhuma -> FAILED, com o motivo")
check(job(j_coleta).status == JobStatus.FAILED and '"erro"' in job(j_coleta).progresso_json,
      f"coleta parada com aviso: o motivo da falha fica no lugar ({job(j_coleta).progresso_json})")
check(job(j_drive).status == JobStatus.FAILED and '"fase": "enviando"' in job(j_drive).progresso_json,
      "envio ao Drive parado: o progresso dele continua")

# faxina dos marcadores e reenvio das dead letters gravadas com o broker fora
with SessionLocal() as s:
    s.add(UnidadeFeita(job_id=j_parado, unidade="velha", criada_em=agora - timedelta(days=8)))
    s.add(UnidadeFeita(job_id=j_vivo, unidade="velha", criada_em=agora - timedelta(days=8)))
    s.add(TarefaReentrega(task_id="antiga", entregas=2, atualizada_em=agora - timedelta(days=8)))
    s.add(DeadLetter(task="app.tasks.discover_page", payload=json.dumps({"job_id": "x"}), reason="broker fora"))
    s.commit()
dlx = []
tasks.broker.send_to_dead = lambda payload, reason: dlx.append(payload) or True  # o broker voltou
r = tasks.reconcile_stalled()
tasks.broker.send_to_dead = lambda payload, reason: False
with SessionLocal() as s:
    check(s.get(UnidadeFeita, (j_parado, "velha")) is None and s.get(UnidadeFeita, (j_vivo, "velha")) is not None,
          "faxina: marcadores velhos so de jobs encerrados")
    check(s.get(TarefaReentrega, "antiga") is None, "faxina: contagem de reentregas antiga")
    restantes = s.scalar(select(func.count()).select_from(DeadLetter))
check(restantes == 0 and r["dead_letters_reenviadas"] >= 1 and dlx,
      f"dead letters gravadas no banco voltam para a fila de erros ({r['dead_letters_reenviadas']})")

# ---------- 7. mensagem venenosa (derruba o worker): para depois de MAX_REENTREGAS ----------
j = novo_job(pending=1)
did = novo_doc(j)
pl = {"url": f"{BASE}/pesado.pdf", "job_id": str(j), "secretaria_id": str(SEC), "documento_id": str(did)}
t = tasks.download_document
rodou = []
t.run = lambda payload: rodou.append(1)
try:
    t.push_request(id="venenosa-1", delivery_info={"redelivered": False})
    t(pl)  # 1a entrega: nao conta
    t.pop_request()
    t.push_request(id="venenosa-1", delivery_info={"redelivered": True})
    for _ in range(config.MAX_REENTREGAS):
        t(pl)
    ate_limite = len(rodou)
    r = t(pl)
    t.pop_request()
finally:
    del t.run
check(ate_limite == 1 + config.MAX_REENTREGAS, f"ate o limite a tarefa roda normalmente ({ate_limite})")
check(len(rodou) == ate_limite and r is None, "passou do limite: nao roda mais")
with SessionLocal() as s:
    mortas = [json.loads(x.payload) for x in s.scalars(select(DeadLetter)).all()]
check(doc(did).status_download == DownloadStatus.FAILED and "interrompida" in (doc(did).erro or "")
      and pend(j) == 0, f"documento FAILED com o motivo: {doc(did).erro!r}")
check(any(isinstance(m, dict) and m.get("documento_id") == str(did) for m in mortas),
      "vai para a fila de erros (aqui gravada no banco: broker fora)")

# voltas espacadas (reinicio numa atualizacao, canal fechado pelo RabbitMQ) nao se somam
with SessionLocal() as s:
    s.add(TarefaReentrega(task_id="espacada-1", entregas=config.MAX_REENTREGAS,
                          atualizada_em=datetime.now(timezone.utc) - timedelta(hours=13)))
    s.add(TarefaReentrega(task_id="seguida-1", entregas=config.MAX_REENTREGAS,
                          atualizada_em=datetime.now(timezone.utc) - timedelta(hours=2)))
    s.commit()
check(tasks._conta_reentrega("espacada-1") == 1 and tasks._conta_reentrega("espacada-1") == 2,
      "volta 13 h depois da anterior: a contagem recomeca (tarefa saudavel nao vai para a fila de erros)")
check(tasks._conta_reentrega("seguida-1") == config.MAX_REENTREGAS + 1,
      "volta 2 h depois da anterior (morreu de novo): soma")

# ---------- 8. tarefa longa: limite de tempo nos anexos continua numa tarefa nova ----------
estado = {"docs": "estoura", "linhas": [{"a": 1}]}


def _docs(recorte, siglas):
    if estado["docs"] == "estoura":
        raise SoftTimeLimitExceeded()
    return iter([])


def _linhas(recorte, siglas):
    if estado["linhas"] == "estoura":
        raise SoftTimeLimitExceeded()
    return iter(estado["linhas"])


transparencia.DATASETS["longo_t"] = transparencia.DatasetSpec(
    "longo_t", "mes", lambda: [], lambda a, m: [], _linhas, iter_docs=_docs)
with SessionLocal() as s:
    tsec = tasks.get_or_create_transparencia(s)
    TSEC = tsec.id


def unidade_dataset():
    jid = novo_job(pending=1, tipo="longo_t")
    with SessionLocal() as s:
        d = Documento(secretaria_id=TSEC, job_id=jid, status_download=DownloadStatus.PENDING,
                      url_origem=f"transparencia://longo_t/2025/01/{uuid.uuid4().hex[:8]}")
        s.add(d)
        s.commit()
        return jid, d.id


jid, did = unidade_dataset()
base = {"dataset": "longo_t", "job_id": str(jid), "documento_id": str(did), "recorte": {"ano": 2025, "mes": 1},
        "orgao": "SESPA"}
tasks.fetch_dataset_mes.run(dict(base))
cont = [p for n, _, p in publicados if n == "fetch_dataset_mes"]
check(len(cont) == 1 and cont[0]["continuacao"] == 1 and doc(did).status_download == DownloadStatus.PENDING
      and pend(jid) == 1, "tempo esgotado nos anexos: continua numa tarefa nova, unidade segue aberta")
check(publicados[-1][1] == tasks._id_tarefa(jid, "mes", did, "cont", 1), "continuacao com id fixo")
publicados.clear()
tasks.fetch_dataset_mes.run({**base, "continuacao": config.MAX_CONTINUACOES})
check(doc(did).status_download == DownloadStatus.FAILED and "tempo limite" in doc(did).erro and pend(jid) == 0,
      f"depois de {config.MAX_CONTINUACOES} continuacoes desiste com o motivo")

# anexos demoraram mais da metade do limite: o CSV vai para uma tarefa nova
jid, did = unidade_dataset()
base.update(job_id=str(jid), documento_id=str(did))
estado["docs"] = "ok"
limite_real, config.TAREFA_LIMITE_BRANDO_S = config.TAREFA_LIMITE_BRANDO_S, -1
tasks.fetch_dataset_mes.run(dict(base))
config.TAREFA_LIMITE_BRANDO_S = limite_real
cont = [p for n, _, p in publicados if n == "fetch_dataset_mes"]
check(len(cont) == 1 and cont[0]["anexos_feitos"] is True, "anexos demorados: CSV numa tarefa nova")
publicados.clear()
estado["docs"] = "estoura"  # a continuacao nao pode voltar aos anexos
# continuacao enfileirada pela versao anterior (sem n_pendentes_anexos): a falha conta como pendente
antiga = {k: v for k, v in cont[0].items() if k != "n_pendentes_anexos"}
tasks.fetch_dataset_mes.run({**antiga, "falhas_anexos": ["edital.pdf: HTTP 500"], "n_falhas_anexos": 1})
d = doc(did)
check(d.status_download == DownloadStatus.SUCCESS and d.minio_path and "1 documento(s) anexo(s)" in (d.erro or "")
      and d.anexos_pendentes is True,
      f"continuacao grava o CSV e mantem a falha dos anexos (pendente, refeita depois): {d.erro!r}")

# tempo esgotado montando o CSV: falha com o motivo (nao "varias tentativas")
jid, did = unidade_dataset()
estado.update(docs="ok", linhas="estoura")
tasks.fetch_dataset_mes.run({**base, "job_id": str(jid), "documento_id": str(did)})
check(doc(did).status_download == DownloadStatus.FAILED and "tempo limite" in (doc(did).erro or "")
      and pend(jid) == 0, f"tempo esgotado no CSV: {doc(did).erro!r}")

check(tasks.motivo_legivel(SoftTimeLimitExceeded()).startswith("passou do tempo limite"),
      "motivo legivel do tempo esgotado")
check(tasks.enviar_drive.acks_late is False and tasks.enviar_drive.time_limit > 24 * 3600,
      "envio ao Drive: confirmado ao comecar e com limite de dias (nao volta a fila a cada 4 h)")

print("\nRESULTADO:", "tudo OK" if falhas == 0 else f"{falhas} falha(s)")
raise SystemExit(1 if falhas else 0)
