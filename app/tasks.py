import csv
import hashlib
import io
import json
import logging
import mimetypes
import os
from typing import Optional
import re
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, unquote, urldefrag, urljoin, urlparse, urlunparse

import httpx
import pika
import regex
from bs4 import BeautifulSoup
from celery import Task
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import worker_ready
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, OperationalError as SAOperationalError
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from app import (
    auto_dados, broker, coleta, config, drive, http_client, notificacoes, rede, segredos, spa_js, storage,
    transparencia,
)
from app.celery_app import celery
from app.database import SessionLocal, init_db
from app.erros import ErroTransitorio, PaginaDeErro, RespostaInvalida
from app.models import (
    ColetaFila,
    CrawledPage,
    DeadLetter,
    Documento,
    DownloadStatus,
    JobPending,
    JobStatus,
    ScrapingJob,
    Secretaria,
    TarefaReentrega,
    UnidadeFeita,
)

log = logging.getLogger(__name__)

SPOOL_MAX_BYTES = 64 * 1024 * 1024
PDF_MAGIC = b"%PDF-"
ZIP_MAGIC = b"PK"  # .zip e .xlsx (planilha) comecam assim
RAR_MAGIC = b"Rar!"  # ha sites que publicam .rar com nome .zip
_EXT_ARQUIVO = (".pdf", ".zip", ".xlsx", ".docx", ".rar")
_TIPOS = {".pdf": "application/pdf", ".zip": "application/zip",
          ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          ".rar": "application/vnd.rar"}
SKIP_SCHEMES = ("mailto:", "javascript:", "tel:", "#")

# urllib3: falhas de rede sao tao transientes quanto as de download — sem
# isso a task morria direto na DLX.
TRANSIENT_ERRORS = (
    httpx.HTTPError,
    SAOperationalError,
    ConnectionError,
    TimeoutError,
    Urllib3HTTPError,
    # resposta nao-JSON (ex.: pagina HTML de erro com status 200 — pods
    # derrubados no gateway) — transitiva por natureza
    json.JSONDecodeError,
    # coletores: fonte fora do ar ou resposta fora do formato (nunca "sem dados")
    ErroTransitorio,
)
# RespostaInvalida de formato (nao PaginaDeErro): so esta(s) nova(s) tentativa(s)
# — ver DeadLetterTask.retry
RETRIES_FORMATO = 1

DEAD_REQUEUEABLE = (
    "app.tasks.discover_page",
    "app.tasks.download_document",
    "app.tasks.discover_dataset",
    "app.tasks.fetch_dataset_mes",
    "app.tasks.coletar_fonte",
)


@worker_ready.connect
def _on_worker_ready(**_kwargs):
    # migracoes idempotentes tambem no worker: num rebuild ele pode subir antes
    # da API e gravar um valor novo (ex.: SEM_DADOS) que o banco ainda nao tem
    init_db(attempts=10, delay=3)
    storage.pronto(attempts=5, delay=3)
    # arquivos de versoes antigas ficaram so para o root: corrige em segundo plano
    import threading

    def _perm():
        try:
            n = storage.corrige_permissoes()
            if n:
                log.info("Permissoes corrigidas em %d arquivos/pastas", n)
        except Exception:
            log.exception("Falha ao corrigir permissoes")
    threading.Thread(target=_perm, daemon=True).start()
    conn = broker._connect()
    try:
        broker.declare_topology(conn.channel())
    finally:
        conn.close()


# ---------- helpers de job (contador em voo -> COMPLETED quando drena) ----------


def _uuid(valor) -> uuid.UUID:
    return valor if isinstance(valor, uuid.UUID) else uuid.UUID(str(valor))


def _inc_pending(session, job_id: uuid.UUID, n: int = 1) -> None:
    session.execute(
        update(JobPending)
        .where(JobPending.job_id == job_id)
        .values(pending=JobPending.pending + n, atividade_em=func.now())
    )


def finish_task_unit(session, job_id: uuid.UUID | None, unidade: str | None = None,
                     filhos: list | None = None) -> None:
    """Desconta UMA unidade do job; zerando, marca o job COMPLETED (faz o commit).

    `unidade` (id da tarefa) torna o desconto idempotente: a mesma unidade
    descontada de novo (mensagem reentregue, retry, fila de erros) nao conta —
    antes o contador zerava antes da hora e o job aparecia concluido com
    trabalho rodando. `filhos`: tarefas filhas gravadas junto, publicadas
    depois do commit por _publica_filhos."""
    if job_id is None:
        return
    job_id = _uuid(job_id)
    if unidade is not None:
        nova = session.execute(
            pg_insert(UnidadeFeita)
            .values(job_id=job_id, unidade=str(unidade)[:64],
                    filhos=json.dumps(filhos, ensure_ascii=False) if filhos else None)
            .on_conflict_do_nothing(index_elements=["job_id", "unidade"])
            .returning(UnidadeFeita.unidade)
        ).scalar_one_or_none()
        if nova is None:
            log.info("Unidade %s do job %s ja tinha sido descontada — ignorada", unidade, job_id)
            session.commit()
            return
    remaining = session.execute(
        update(JobPending)
        .where(JobPending.job_id == job_id)
        .values(pending=JobPending.pending - 1, atividade_em=func.now())
        .returning(JobPending.pending)
    ).scalar_one_or_none()
    if remaining is None:
        # job excluido enquanto a task estava na fila: nada a descontar (antes
        # dava 'No row was found' e a task ia para a fila de erros)
        log.info("Job %s nao existe mais — unidade ignorada", job_id)
        session.commit()
        return
    if remaining <= 0:
        session.execute(
            update(ScrapingJob)
            .where(ScrapingJob.id == job_id, ScrapingJob.status == JobStatus.RUNNING)
            .values(status=JobStatus.COMPLETED, completed_at=datetime.now(timezone.utc))
        )
    session.commit()


def _conclui_se_drenou(session, *job_ids) -> None:
    """Tarefas 'refazer' terminam quando nao resta documento PENDING delas. O
    contador nao basta: um documento pode ser fechado por uma tentativa ANTIGA
    (de outra tarefa) ainda na fila, e a tarefa nova ficaria 'em andamento' a 100%."""
    for jid in {j for j in job_ids if j}:
        jid = jid if isinstance(jid, uuid.UUID) else uuid.UUID(str(jid))
        resta = session.execute(
            select(Documento.id).where(
                Documento.job_id == jid, Documento.status_download == DownloadStatus.PENDING
            ).limit(1)
        ).first()
        if resta is None:
            session.execute(
                update(ScrapingJob)
                .where(ScrapingJob.id == jid, ScrapingJob.status == JobStatus.RUNNING,
                       ScrapingJob.tipo == "refazer")
                .values(status=JobStatus.COMPLETED, completed_at=datetime.now(timezone.utc))
            )
    session.commit()


def _fecha_documento(session, documento_id: uuid.UUID, job_id: uuid.UUID | None, **values) -> None:
    """Grava o resultado final do documento e desconta a pendencia do job SO se
    ele ainda estava PENDING. Idempotente: reentrega da mensagem, reprocesso da
    fila de erros ou o reconciliador nao descontam o mesmo item duas vezes (antes
    o contador ficava negativo e o job aparecia concluido com trabalho rodando).
    O resultado e gravado mesmo se o reconciliador ja tinha marcado FAILED."""
    linha = session.execute(
        select(Documento.status_download, Documento.job_id)
        .where(Documento.id == documento_id)
        .with_for_update()
    ).first()
    anterior, job_do_doc = (linha[0], linha[1]) if linha else (None, None)
    if values.get("status_download") in (DownloadStatus.SUCCESS, DownloadStatus.SEM_DADOS):
        values.setdefault("erro", None)  # deu certo: apaga o motivo de uma falha antiga
    values.setdefault("anexos_pendentes", None)  # so a coleta de dataset marca (ver fetch_dataset_mes)
    session.execute(update(Documento).where(Documento.id == documento_id).values(**values))
    if anterior == DownloadStatus.PENDING:
        finish_task_unit(session, job_id)  # faz o commit
    else:
        session.commit()
    _conclui_se_drenou(session, job_id, job_do_doc)


def _job_cancelado(job_id: uuid.UUID) -> bool:
    """True se o usuario cancelou o job pelo painel — as tasks restantes da fila
    viram no-op (nao baixam, nao enfileiram mais nada)."""
    with SessionLocal() as s:
        st = s.execute(
            select(ScrapingJob.status).where(ScrapingJob.id == job_id)
        ).scalar_one_or_none()
    return st == JobStatus.CANCELLED


def _trava_job_ativo(session, job_id: uuid.UUID) -> bool:
    """Trava o contador do job ate o commit e diz se o job continua RUNNING.
    O cancelamento trava o mesmo contador: ou ele espera esta transacao (e ve,
    e limpa, os documentos que ela criou) ou esta transacao ve o job cancelado e
    nao cria nada — antes, documentos gravados logo apos o cancelamento ficavam
    PENDING para sempre. Mesma ordem de travas de finish_task_unit (contador e
    depois o job): sem impasse entre as duas."""
    session.execute(
        select(JobPending.pending).where(JobPending.job_id == job_id).with_for_update()
    ).first()
    st = session.execute(select(ScrapingJob.status).where(ScrapingJob.id == job_id)).scalar_one_or_none()
    return st == JobStatus.RUNNING


def _id_tarefa(job_id, *partes) -> str:
    """Id DETERMINISTICO de uma tarefa filha (mesmo job + mesma pagina/documento =
    mesmo id). Publicar de novo, na reentrega do pai, nao cria unidade nova: o
    desconto continua acontecendo uma vez so."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "|".join([str(job_id), *map(str, partes)])))


def _unidade_registrada(job_id, unidade) -> tuple[bool, list]:
    """(a unidade ja gravou o resultado?, filhos ainda nao publicados)."""
    if unidade is None:
        return False, []
    with SessionLocal() as s:
        linha = s.execute(
            select(UnidadeFeita.filhos).where(
                UnidadeFeita.job_id == _uuid(job_id), UnidadeFeita.unidade == str(unidade)[:64]
            )
        ).first()
    if linha is None:
        return False, []
    return True, (json.loads(linha[0]) if linha[0] else [])


# tarefas que podem ser filhas (publicadas a partir da lista gravada no banco)
_TAREFAS_FILHAS = ("discover_page", "download_document", "fetch_dataset_mes")


def _filho(tarefa: str, task_id: str, payload: dict, documento_id=None) -> dict:
    return {"t": tarefa, "id": task_id, "p": payload, "doc": str(documento_id) if documento_id else None}


def _publica_filhos(job_id, unidade, filhos: list) -> None:
    """Publica as tarefas filhas gravadas junto com a unidade. A que nao entra
    na fila e fechada na hora (documento FAILED / unidade descontada) para o job
    nao esperar por ela para sempre. No fim, apaga a lista ja publicada."""
    job_id = _uuid(job_id)
    for f in filhos or []:
        if f.get("t") not in _TAREFAS_FILHAS:
            log.error("Tarefa filha desconhecida ignorada: %r", f.get("t"))
            continue
        try:
            globals()[f["t"]].apply_async(args=[f["p"]], task_id=f["id"])
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            log.exception("Falha ao enfileirar %s — fechando a unidade", f["t"])
            with SessionLocal() as s:
                if f.get("doc"):
                    _fecha_documento(s, uuid.UUID(f["doc"]), job_id, status_download=DownloadStatus.FAILED,
                                     erro="Não consegui pôr na fila de download")
                else:
                    finish_task_unit(s, job_id, f["id"])
    if unidade is not None and filhos:
        with SessionLocal() as s:
            s.execute(
                update(UnidadeFeita)
                .where(UnidadeFeita.job_id == job_id, UnidadeFeita.unidade == str(unidade)[:64])
                .values(filhos=None)
            )
            s.commit()


def _ja_feita(job_id, unidade) -> bool:
    """Reentrega de uma unidade que ja gravou o resultado: so publica o que
    faltou publicar (o worker caiu entre gravar e publicar) e encerra."""
    feita, filhos = _unidade_registrada(job_id, unidade)
    if not feita:
        return False
    if filhos:
        log.warning("Unidade %s do job %s reentregue: publicando de novo %d tarefa(s) filha(s)",
                    unidade, job_id, len(filhos))
        _publica_filhos(job_id, unidade, filhos)
    return True


_BATIMENTOS: dict = {}


def _batimento(job_id=None, documento_id=None, intervalo_s: float = 60) -> None:
    """Registra que o trabalho esta vivo (o reconciliador nao o trata como
    perdido). No maximo uma gravacao por `intervalo_s` para cada item."""
    chave = str(documento_id or job_id)
    agora = time.monotonic()
    if agora - _BATIMENTOS.get(chave, float("-inf")) < intervalo_s:
        return
    if len(_BATIMENTOS) > 10000:
        _BATIMENTOS.clear()
    _BATIMENTOS[chave] = agora
    try:
        with SessionLocal() as s:
            if documento_id:
                s.execute(update(Documento).where(Documento.id == _uuid(documento_id))
                          .values(atividade_em=func.now()))
            if job_id:
                s.execute(update(JobPending).where(JobPending.job_id == _uuid(job_id))
                          .values(atividade_em=func.now()))
            s.commit()
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        log.warning("Nao consegui registrar a atividade (job %s, doc %s)", job_id, documento_id, exc_info=True)


def _effective_depth(secretaria, max_depth: int | None) -> int:
    """Precedencia: parametro do disparo > coluna da secretaria > default global."""
    if max_depth is not None:
        return max_depth
    if secretaria.max_depth is not None:
        return secretaria.max_depth
    return config.DISCOVERY_MAX_DEPTH


def start_job_for_secretaria(
    session, secretaria, force_full_scrape: bool, max_depth: int | None = None
) -> ScrapingJob:
    """Cria o job e enfileira a URL base na q.discovery. Chamado pela API e pelo beat."""
    job = ScrapingJob(secretaria_id=secretaria.id, status=JobStatus.RUNNING)
    session.add(job)
    session.flush()
    session.add(JobPending(job_id=job.id, pending=1))
    session.commit()
    try:
        _enqueue_discover(
            secretaria.url_base, job.id, secretaria.id, 0, force_full_scrape,
            max_depth=_effective_depth(secretaria, max_depth),
        )
    except Exception:
        # Sem publish o job nunca drenaria — marca FAILED em vez de zumbi.
        log.exception("Falha ao enfileirar seed do job %s", job.id)
        session.execute(
            update(ScrapingJob)
            .where(ScrapingJob.id == job.id)
            .values(status=JobStatus.FAILED, completed_at=datetime.now(timezone.utc))
        )
        session.commit()
        raise
    return job


def _enqueue_discover(url, job_id, secretaria_id, depth, force, max_depth, render=False):
    discover_page.apply_async(
        args=[_payload_discover(url, job_id, secretaria_id, depth, force, max_depth, render)]
    )


ERRO_LINK_QUEBRADO = "Link quebrado ou bloqueado"
ERRO_NAO_PDF = "Não é PDF"
# motivos que nao adianta tentar de novo (o arquivo nao existe / nao e PDF)
ERROS_PERMANENTES = (ERRO_LINK_QUEBRADO, ERRO_NAO_PDF)


class TarefaInterrompida(Exception):
    """A mensagem voltou a fila vezes demais: o processo morre no meio dela."""


def motivo_legivel(exc: BaseException) -> str:
    """Motivo de uma falha em portugues, para o painel."""
    if isinstance(exc, (TarefaInterrompida, rede.DestinoBloqueado, ArquivoGrande, http_client.RespostaGrande)):
        return str(exc)
    if isinstance(exc, SoftTimeLimitExceeded):
        return f"passou do tempo limite da tarefa ({config.TAREFA_LIMITE_BRANDO_S // 60} min)"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"o site respondeu HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "o site não respondeu a tempo"
    if isinstance(exc, httpx.ConnectError):
        return "não consegui conectar ao site"
    if isinstance(exc, json.JSONDecodeError):
        return "a API respondeu algo que não é JSON (fora do ar?)"
    return f"{exc.__class__.__name__}: {str(exc)[:200]}"


# tarefas que ABREM o job: se uma delas morre e o job fica sem nenhum arquivo,
# o job falhou (antes aparecia "concluido, nada novo")
_TAREFAS_RAIZ = ("app.tasks.discover_dataset", "app.tasks.coletar_fonte")


def _falha_da_raiz(job_id, motivo: str) -> None:
    jid = _uuid(job_id)
    with SessionLocal() as s:
        tem_arquivo = s.execute(
            select(Documento.id).where(Documento.job_id == jid,
                                       Documento.status_download == DownloadStatus.SUCCESS).limit(1)
        ).first()
        if tem_arquivo is None:
            s.execute(
                update(ScrapingJob)
                .where(ScrapingJob.id == jid, ScrapingJob.status == JobStatus.COMPLETED)
                .values(status=JobStatus.FAILED, progresso_json=json.dumps({"erro": motivo}, ensure_ascii=False))
            )
            s.commit()


# voltas a fila mais espacadas que isto nao se somam: a mensagem venenosa volta
# logo (o processo morre e a mensagem e reentregue em minutos, no maximo umas
# horas se esperou a vez no worker); reinicio do sistema numa atualizacao ou um
# canal fechado pelo RabbitMQ sao raros e espacados — somados por dias, mandavam
# uma tarefa saudavel para a fila de erros
_JANELA_REENTREGA = timedelta(hours=12)


def _conta_reentrega(task_id: str) -> int:
    """Soma uma volta a fila desta mensagem (processo morreu no meio); recomeca
    do 1 se a volta anterior foi ha mais de _JANELA_REENTREGA."""
    with SessionLocal() as s:
        n = s.execute(
            pg_insert(TarefaReentrega)
            .values(task_id=str(task_id)[:64], entregas=1)
            .on_conflict_do_update(
                index_elements=["task_id"],
                set_={
                    "entregas": case(
                        (TarefaReentrega.atualizada_em < func.now() - _JANELA_REENTREGA, 1),
                        else_=TarefaReentrega.entregas + 1,
                    ),
                    "atualizada_em": func.now(),
                },
            )
            .returning(TarefaReentrega.entregas)
        ).scalar_one()
        s.commit()
    return n


class DeadLetterTask(Task):
    """Ao esgotar os retries, publica o payload na DLX para analise manual."""

    abstract = True

    def __call__(self, *args, **kwargs):
        # Mensagem venenosa: com acks_late + reject_on_worker_lost, a tarefa que
        # derruba o processo (falta de memoria, arquivo gigante) volta a fila
        # SEMPRE e trava o worker num ciclo sem fim. Depois de MAX_REENTREGAS
        # voltas, ela vai para a fila de erros e a unidade e fechada.
        # (chama self.run direto: Task.__call__ empilharia um request sem o id)
        info = getattr(self.request, "delivery_info", None) or {}
        tid = getattr(self.request, "id", None)
        if info.get("redelivered") and tid:
            try:
                n = _conta_reentrega(tid)
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                log.warning("Nao consegui contar a reentrega de %s", tid, exc_info=True)
                n = 0
            if n > config.MAX_REENTREGAS:
                exc = TarefaInterrompida(
                    f"a tarefa foi interrompida {n} vezes no meio (falta de memória ou o "
                    "processo caiu) — desisti para não travar o sistema"
                )
                log.error("Mensagem venenosa %s[%s]: %s", self.name, tid, exc)
                self.on_failure(exc, tid, args, kwargs, None)
                return None
        return self.run(*args, **kwargs)

    def retry(self, args=None, kwargs=None, exc=None, throw=True, eta=None, countdown=None,
              max_retries=None, **options):
        # Resposta fora do formato (RespostaInvalida que nao e pagina de erro) em
        # geral nao muda sozinha: so RETRIES_FORMATO novas tentativas, nao as
        # MAX_RETRIES — cada uma refaz a unidade inteira, com espera de ate 1 h.
        # (sem passar max_retries ao Celery: ele o guarda na instancia da tarefa,
        # e o valor valeria para as proximas execucoes do mesmo worker)
        if (isinstance(exc, RespostaInvalida) and not isinstance(exc, PaginaDeErro)
                and self.request.retries >= RETRIES_FORMATO):
            raise exc
        return super().retry(args=args, kwargs=kwargs, exc=exc, throw=throw, eta=eta,
                             countdown=countdown, max_retries=max_retries, **options)

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        payload = args[0] if args else kwargs
        log.error("Task %s morta apos retries: %s", self.name, exc)
        dead = {"task": self.name, "payload": payload}
        if not broker.send_to_dead(dead, str(exc)):
            # Broker fora do ar — persiste local para nao perder o dead letter
            # (reconcile_stalled reenvia para a fila de erros quando ele voltar)
            try:
                with SessionLocal() as s:
                    s.add(
                        DeadLetter(
                            task=self.name,
                            payload=json.dumps(payload, default=str),
                            reason=str(exc),
                        )
                    )
                    s.commit()
            except Exception:
                log.exception("Falha ao persistir dead letter local")
        job_id = (payload or {}).get("job_id") if isinstance(payload, dict) else None
        doc_id = (payload or {}).get("documento_id") if isinstance(payload, dict) else None
        try:
            with SessionLocal() as s:
                if doc_id:
                    _fecha_documento(
                        s, uuid.UUID(doc_id), job_id,
                        status_download=DownloadStatus.FAILED,
                        erro=f"Falhou depois de várias tentativas: {motivo_legivel(exc)}",
                    )
                elif job_id:
                    # unidade sem documento (pagina, enumeracao, coleta): pelo id da
                    # tarefa, para nao descontar de novo numa reentrega
                    finish_task_unit(s, job_id, task_id)
            if job_id and not doc_id and (
                self.name in _TAREFAS_RAIZ
                or (self.name == "app.tasks.discover_page" and not int(payload.get("depth") or 0))
            ):
                _falha_da_raiz(job_id, motivo_legivel(exc))
        except Exception:
            log.exception("Falha ao fechar unidade morta (job=%s doc=%s)", job_id, doc_id)


# ---------- extracao de links ----------

_TRACKING_RE = re.compile(r"^(utm_|fbclid$|gclid$|mc_cid$|mc_eid$)", re.I)


def normalize_url(url: str) -> str:
    """Canoniza para dedup: host/scheme minusculo, porta default fora,
    query params ordenados e sem trackers — sem decodificar valores
    (evita corromper '+' legitimo em querystrings malformadas)."""
    p = urlparse(url)
    scheme = p.scheme.lower()
    netloc = p.netloc.lower()
    if (scheme == "http" and netloc.endswith(":80")) or (
        scheme == "https" and netloc.endswith(":443")
    ):
        netloc = netloc.rsplit(":", 1)[0]
    pairs = [
        kv for kv in p.query.split("&")
        if kv and not _TRACKING_RE.match(kv.split("=", 1)[0])
    ]
    return urlunparse(
        (scheme, netloc, p.path or "/", p.params, "&".join(sorted(pairs)), "")
    )


def _page_key(url: str) -> str:
    return hashlib.sha256(normalize_url(url).encode()).hexdigest()


def _claim_page(session, url: str, job_id: uuid.UUID, force: bool = False) -> bool:
    """Tenta reclamar a pagina p/ este crawl. True = pode raspar (nova ou
    claim expirada); False = outro job/worker raspou dentro da janela.
    Com `force`, ignora a janela de outras rodadas. Nos dois casos cada pagina
    e visitada UMA vez por execucao (senao as paginas que linkam umas as outras
    fazem a fila crescer sem fim num job longo, e a tarefa da pagina deixa de
    ter um id unico dentro do job)."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=config.CRAWL_DEDUP_HOURS)
    outro_job = CrawledPage.job_id.is_distinct_from(job_id)
    refazer = outro_job if force else (outro_job & (CrawledPage.crawled_at < cutoff))
    claimed = session.execute(
        pg_insert(CrawledPage)
        .values(url_hash=_page_key(url), url=url, job_id=job_id)
        .on_conflict_do_update(
            index_elements=["url_hash"],
            set_={"crawled_at": func.now(), "job_id": job_id},
            where=refazer,
        )
        .returning(CrawledPage.url_hash)
    ).scalar_one_or_none()
    return claimed is not None


def _marca_lida(session, url: str, job_id: uuid.UUID) -> None:
    """Registra que a pagina foi LIDA agora (cria ou atualiza o horario). Sem isso,
    reler uma pagina na mesma execucao nao mexia no crawled_at, e o painel parecia
    parado em 'ultima pagina lida'."""
    session.execute(
        pg_insert(CrawledPage)
        .values(url_hash=_page_key(url), url=url, job_id=job_id)
        .on_conflict_do_update(
            index_elements=["url_hash"], set_={"crawled_at": func.now(), "job_id": job_id}
        )
    )


def extract_links(
    page_url: str, html: str, pdf_filtro: str | None = None
) -> tuple[list[str], list[str]]:
    soup = BeautifulSoup(html, "html.parser")
    docs, pages = [], []
    base_netloc = urlparse(normalize_url(page_url)).netloc
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.lower().startswith(SKIP_SCHEMES):
            continue
        abs_url, _ = urldefrag(urljoin(page_url, href))
        if urlparse(abs_url).scheme not in ("http", "https"):
            continue
        google = spa_js.links_google(abs_url, a.get_text(" ", strip=True))
        if google or re.search(r"(?:drive|docs)\.google\.com/", abs_url):  # Drive/Sheets/pasta: o link nao termina em .pdf
            docs += [normalize_url(g) for g in google]
            continue
        abs_url = normalize_url(abs_url)
        # .pdf no path OU na query (ex: arquivo.php?arq=/doc.pdf) — magic bytes valida falso-positivo
        if any(e in abs_url.lower() for e in _EXT_ARQUIVO):
            if _pdf_allow(abs_url, pdf_filtro):
                docs.append(abs_url)
            # fora da whitelist: descarta — PDF nao e pagina navegavel e
            # enfileirar como discover so queimaria uma task a toa
        elif urlparse(abs_url).netloc == base_netloc:
            pages.append(abs_url)
    return docs, pages


FILTRO_TIMEOUT_S = 0.5
_FILTROS_LENTOS: set[str] = set()


def _pdf_allow(url: str, filtro: str | None = None) -> bool:
    """Whitelist do crawl. `filtro` e o da fonte (None = padrao global
    CRAWL_PDF_ALLOW, so material financeiro; "" = baixa tudo). Expressao
    escrita no painel + URL tirada de pagina de terceiros: com o modulo `re`,
    uma repeticao aninhada travava o worker por horas; aqui cada conferencia
    tem tempo maximo (passou = o link nao entra, com aviso no log)."""
    allow = config.CRAWL_PDF_ALLOW if filtro is None else filtro
    if not allow:
        return True
    try:
        return regex.search(allow, unquote(url), regex.IGNORECASE, timeout=FILTRO_TIMEOUT_S) is not None
    except TimeoutError:
        if allow not in _FILTROS_LENTOS:
            _FILTROS_LENTOS.add(allow)
            log.warning("Filtro de PDFs %r demorou mais de %.1f s num link e foi ignorado para ele — "
                        "simplifique a expressao (repeticao aninhada?)", allow, FILTRO_TIMEOUT_S)
        return False


def _filename_from_url(url: str) -> str:
    """Extrai o nome do PDF do path ou de um param da query; fallback por hash."""
    parsed = urlparse(url)
    candidates = [parsed.path] + [
        v for vals in parse_qs(parsed.query).values() for v in vals
    ]
    for cand in candidates:
        name = unquote(cand).rsplit("/", 1)[-1]
        if name.lower().endswith(_EXT_ARQUIVO):
            return re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    return f"doc-{hashlib.sha256(url.encode()).hexdigest()[:8]}.pdf"


# Pasta de ano no path: '2024', '2023-01' (Drupal), '2023_05', '2024.03.15'
_ANO_PASTA_RE = re.compile(r"^((?:19|20)\d{2})(?:[-_.]\d{1,2}){0,2}$")
_ANO_NOME_RE = re.compile(r"(?<!\d)(20\d{2})(?!\d)")


def _ano_do_documento(url: str, filename: str) -> str:
    for part in urlparse(url).path.split("/"):
        m = _ANO_PASTA_RE.match(unquote(part))
        if m:
            return m.group(1)
    m = _ANO_NOME_RE.search(filename)
    return m.group(1) if m else "unknown"


def _minio_path(sigla: str, url: str) -> str:
    """bucket/<sigla>/<ano>/<nome>__<tag>.pdf — a tag (hash da URL) garante um
    caminho por URL: dois PDFs com o mesmo nome no mesmo ano (ex.: relatorio
    mensal de nome fixo) nao se sobrescrevem mais. Deterministico: a mesma URL
    sempre cai no mesmo caminho (retries e workers paralelos nao colidem)."""
    filename = _filename_from_url(url)
    year = _ano_do_documento(url, filename)
    if not filename.startswith("doc-"):  # fallback ja e derivado do hash da URL
        stem, ext = os.path.splitext(filename)
        # nome curto: ha portais com nome de arquivo de 300+ caracteres (o
        # banco recusava e o Windows tem limite de ~260 no caminho inteiro).
        # A tag mantem o nome unico mesmo cortado.
        stem = stem[:100].rstrip("._-") or "doc"
        tag = hashlib.sha256(url.encode()).hexdigest()[:8]
        filename = f"{stem}__{tag}{ext or '.pdf'}"
    return f"{config.MINIO_BUCKET}/{sigla.lower()}/{year}/{filename}"


def _caminho_com_versao(path: str, digest: str) -> str:
    """'b/sigla/2024/edital__1a2b3c4d.pdf' -> '...edital__1a2b3c4d__v<8 do sha>.pdf':
    conteudo novo de um arquivo que outro documento ainda usa."""
    base, ext = os.path.splitext(path)
    return f"{base}__v{digest[:8]}{ext}"


def _minio_path_antigo(sigla: str, url: str) -> str:
    """Caminho que a versao ANTERIOR gerava (sem o sufixo da URL) — os arquivos
    baixados antes da mudanca continuam com esse nome."""
    filename = _filename_from_url(url)
    year = "unknown"
    for part in urlparse(url).path.split("/"):
        if part.isdigit() and len(part) == 4:
            year = part
            break
    if year == "unknown":
        m = re.search(r"20\d{2}", filename)
        if m:
            year = m.group(0)
    return f"{config.MINIO_BUCKET}/{sigla.lower()}/{year}/{filename}"


def _cabecalho_remoto(url: str) -> tuple[int | None, datetime | None]:
    """Tamanho e data de modificacao informados pelo site, SEM baixar o arquivo
    (requisicao HEAD). (None, None) se o site nao informa ou recusa HEAD."""
    try:
        with http_client.new_client(timeout=15) as c:
            resp = c.head(url)
        if resp.status_code >= 400:
            return None, None
        tam = resp.headers.get("content-length")
        tam = int(tam) if tam and tam.isdigit() else None
        mod = resp.headers.get("last-modified")
        try:
            mod = parsedate_to_datetime(mod) if mod else None
            if mod is not None and mod.tzinfo is None:
                mod = mod.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            mod = None
        return tam, mod
    except (httpx.HTTPError, rede.DestinoBloqueado):
        return None, None  # destino bloqueado: o download em seguida fecha o documento com o motivo


def _tamanho_guardado(path: str) -> int | None:
    """Tamanho do arquivo guardado ('raw-docs/<chave>'); None se nao existe."""
    return storage.tamanho(storage.chave(path))


def _ja_guardado(url, documento_id, job_id, sigla, caminho_proprio, tam_anterior, baixado_em) -> bool:
    """Evita baixar de novo um PDF que ja esta guardado. True = resolvido sem download.

    1. Re-download forcado de um doc que ja tem arquivo: se o site informa o
       MESMO tamanho e uma data de modificacao ANTERIOR ao nosso download, o
       arquivo nao mudou — so confirma.
    2. Doc novo no banco (ex.: fonte excluida e cadastrada de novo), mas o
       arquivo da mesma URL ja esta no armazenamento com o tamanho que o site
       informa — registra sem baixar.
    Sem os cabecalhos (site nao informa), baixa normalmente: na duvida, baixa."""
    if caminho_proprio:
        if not (tam_anterior and baixado_em):
            return False
        tam, mod = _cabecalho_remoto(url)
        if tam != tam_anterior or mod is None or mod > baixado_em:
            return False
        if _tamanho_guardado(caminho_proprio) != tam:
            return False  # arquivo sumiu do armazenamento: baixa de novo
        with SessionLocal() as s:
            _fecha_documento(s, documento_id, job_id, status_download=DownloadStatus.SUCCESS)
        log.info("Sem mudanca no site (tamanho/data iguais) — nao baixado: %s", url)
        return True

    # mais barato primeiro: so consulta o site se ja existe algo guardado
    candidatos = [
        (k, t) for k in dict.fromkeys((_minio_path(sigla, url), _minio_path_antigo(sigla, url)))
        if (t := _tamanho_guardado(k)) is not None
    ]
    if not candidatos:
        return False
    tam, _mod = _cabecalho_remoto(url)
    if tam is None:
        return False
    for key, t in candidatos:
        if t == tam:
            with SessionLocal() as s:
                _fecha_documento(
                    s, documento_id, job_id,
                    minio_path=key, tamanho_bytes=tam, magic_byte_valido=True,
                    status_download=DownloadStatus.SUCCESS,
                    downloaded_at=datetime.now(timezone.utc),
                )
            log.info("Ja estava guardado (%s) — nao baixado: %s", key, url)
            return True
    return False


def _fallback_url(url: str, base_url: str | None) -> str | None:
    """Mesmo path/query no host-base da secretaria — cobre links que apontam pra intranet."""
    if not base_url:
        return None
    parsed, base = urlparse(url), urlparse(base_url)
    if not parsed.netloc or parsed.netloc == base.netloc:
        return None
    return parsed._replace(scheme=base.scheme or parsed.scheme, netloc=base.netloc).geturl()


# ---------- anexos dos datasets (editais, termos, planos de trabalho...) ----------

# primeiros bytes -> extensao (o titulo do anexo nem sempre diz o tipo, e o PNCP
# serve PDF, ZIP, DOCX, XLSX, imagens...)
_ASSINATURAS = (
    (b"%PDF-", ".pdf"),
    (b"PK\x03\x04", ".zip"),
    (b"PK\x05\x06", ".zip"),
    (b"Rar!\x1a\x07", ".rar"),
    (b"7z\xbc\xaf\x27\x1c", ".7z"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", ".doc"),  # Office antigo (doc/xls/ppt)
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"II*\x00", ".tif"),
    (b"MM\x00*", ".tif"),
    (b"{\\rtf", ".rtf"),
)
# extensoes do titulo compativeis com o tipo detectado (senao soma a certa)
_MESMO_TIPO = {
    ".zip": {".zip"},
    ".docx": {".docx", ".docm", ".dotx"},
    ".xlsx": {".xlsx", ".xlsm", ".xltx"},
    ".pptx": {".pptx", ".pptm", ".ppsx"},
    ".doc": {".doc", ".dot"},
    ".xls": {".xls", ".xlt"},
    ".ppt": {".ppt", ".pps"},
    ".jpg": {".jpg", ".jpeg", ".jfif"},
    ".tif": {".tif", ".tiff"},
}


class _AnexoInvalido(Exception):
    """O site devolveu algo que nao e o arquivo (pagina de erro, vazio, grande
    demais, acesso negado): conta como falha do anexo, sem repetir agora.
    definitiva: repetir na proxima coleta nao adianta (acesso negado, acima do
    teto) — a unidade nao fica pendente por causa dele."""

    def __init__(self, msg: str, definitiva: bool = False):
        super().__init__(msg)
        self.definitiva = definitiva


def _extensao_do_zip(tmp) -> str:
    """ZIP, ou documento Office/LibreOffice (que tambem sao ZIP por dentro)."""
    import zipfile

    try:
        tmp.seek(0)
        with zipfile.ZipFile(tmp) as z:
            nomes = set(z.namelist())
            for marca, ext in (("word/document.xml", ".docx"), ("xl/workbook.xml", ".xlsx"),
                               ("ppt/presentation.xml", ".pptx")):
                if marca in nomes:
                    return ext
            if "mimetype" in nomes:
                with z.open("mimetype") as f:
                    tipo = f.read(100)
                for marca, ext in ((b"opendocument.text", ".odt"), (b"opendocument.spreadsheet", ".ods"),
                                   (b"opendocument.presentation", ".odp")):
                    if marca in tipo:
                        return ext
    except (zipfile.BadZipFile, OSError, ValueError, KeyError, RuntimeError, NotImplementedError):
        pass
    finally:
        tmp.seek(0)
    return ".zip"


def _extensao_do_ole(tmp) -> str:
    """Office antigo: o nome do fluxo interno diz se e texto, planilha ou slides."""
    tmp.seek(0)
    trecho = tmp.read(8 * 1024 * 1024)
    tmp.seek(0)
    for marca, ext in (("Workbook", ".xls"), ("Book", ".xls"), ("PowerPoint Document", ".ppt"),
                       ("WordDocument", ".doc")):
        if marca.encode("utf-16-le") in trecho:
            return ext
    return ".doc"


def _extensao_do_conteudo(tmp, primeiros: bytes) -> str | None:
    for assinatura, ext in _ASSINATURAS:
        if primeiros.startswith(assinatura):
            if ext == ".zip":
                return _extensao_do_zip(tmp)
            if ext == ".doc":
                return _extensao_do_ole(tmp)
            return ext
    return None


def _parece_pagina(primeiros: bytes, tipo: str) -> bool:
    """Pagina HTML / resposta JSON no lugar do arquivo (erro com HTTP 200)."""
    cabeca = primeiros.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if cabeca.startswith((b"<!doctype html", b"<html", b"<head", b"<body")) or b"<html" in cabeca:
        return True
    tipo = (tipo or "").split(";")[0].strip().lower()
    return tipo in ("text/html", "application/xhtml+xml", "application/json", "application/problem+json")


class _AnexoSumiu(Exception):
    """404/410: o anexo foi retirado do site (nada a baixar, nao e falha nossa)."""


def _baixa_para_tmp(url: str, tmp) -> tuple[bytes, str, str]:
    """Baixa `url` em `tmp` em partes, com teto de tamanho. Devolve (primeiros
    bytes, sha256, content-type). Erro de servidor/rede sobe (tenta de novo)."""
    limite = config.ARQUIVO_MAX_BYTES
    acima = _AnexoInvalido(_texto_acima_do_limite(limite), definitiva=True)
    sha = hashlib.sha256()
    primeiros, total = b"", 0
    with http_client.new_client() as c, c.stream("GET", url) as resp:
        code = resp.status_code
        if code in (404, 410):
            raise _AnexoSumiu()
        if 400 <= code < 500 and code not in (408, 429):
            raise _AnexoInvalido(f"o site respondeu HTTP {code}", definitiva=True)
        resp.raise_for_status()  # 5xx/408/429: transitorio
        dito = resp.headers.get("content-length", "")
        if dito.isdigit() and int(dito) > limite:
            raise acima
        for chunk in resp.iter_bytes(256 * 1024):
            total += len(chunk)
            if total > limite:
                raise acima
            if len(primeiros) < 512:
                primeiros += chunk[: 512 - len(primeiros)]
            sha.update(chunk)
            tmp.write(chunk)
        tipo = resp.headers.get("content-type", "")
    if not total:
        raise _AnexoInvalido("o site devolveu um arquivo vazio")
    return primeiros, sha.hexdigest(), tipo


def _sha_do_guardado(rel: str) -> str | None:
    try:
        with storage.abrir(rel) as f:
            sha = hashlib.sha256()
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                sha.update(chunk)
            return sha.hexdigest()
    except (OSError, ValueError):
        return None


def _ja_baixado(pasta: str, nome: str) -> bool:
    """O anexo ja esta na pasta: com o nome exato ou com a extensao que o
    conteudo pediu ('123-Edital' -> '123-Edital.pdf')."""
    try:
        nomes = os.listdir(storage.caminho(pasta))
    except (OSError, ValueError):
        return False
    return any(n == nome or (n.startswith(nome + ".") and not n.startswith(".")) for n in nomes)


def _baixa_anexo(dataset: str, doc: dict, seen: Optional[dict] = None) -> str:
    """Baixa um anexo de dataset para <ORGAO>/<dataset>/documentos/<sub>/<nome>.

    doc: {'url','orgao','sub','nome'} + opcionais 'nome_antigo'/'sub_antigo' (o
    nome que versoes antigas usavam: o arquivo antigo e renomeado, sem baixar
    duas copias). O tipo vem do conteudo: se o titulo nao tem a extensao certa,
    ela e somada. Devolve 'existe' | 'novo' | 'migrado' | 'duplicado' (mesmo
    conteudo ja gravado nesta pasta) | 'sumiu' (404/410). Levanta _AnexoInvalido
    (nao veio o arquivo) ou o erro de rede/servidor (vale tentar de novo)."""
    sub = doc.get("sub") or "_avulso"
    pasta = f"{doc['orgao']}/{dataset}/documentos/{sub}"
    nome = doc["nome"]
    if _ja_baixado(pasta, nome):
        return "existe"
    antigo = None
    if doc.get("nome_antigo"):
        rel_antigo = f"{doc['orgao']}/{dataset}/documentos/{doc.get('sub_antigo') or sub}/{doc['nome_antigo']}"
        if rel_antigo != f"{pasta}/{nome}" and storage.existe(rel_antigo):
            antigo = rel_antigo
    with tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES) as tmp:
        try:
            primeiros, sha, tipo = _baixa_para_tmp(doc["url"], tmp)
        except _AnexoSumiu:
            log.warning("Anexo retirado do site (404/410): %s", doc["url"])
            return "sumiu"
        ext = _extensao_do_conteudo(tmp, primeiros)
        if ext is None and _parece_pagina(primeiros, tipo):
            raise _AnexoInvalido("o site devolveu uma página em vez do arquivo")
        ext_nome = os.path.splitext(nome)[1].lower()
        if ext is None:
            final = nome if ext_nome else nome + ".bin"
        elif ext_nome in _MESMO_TIPO.get(ext, {ext}):
            final = nome
        else:
            final = nome + ext
        rel = f"{pasta}/{final}"
        if seen is not None:
            hashes = seen.setdefault(pasta, set())
            if sha in hashes:
                return "duplicado"
            hashes.add(sha)
        if antigo and _sha_do_guardado(antigo) == sha:
            storage.mover(antigo, rel)  # mesmo arquivo, nome novo: nao guarda duas copias
            log.info("Anexo renomeado: %s -> %s", antigo, rel)
            return "migrado"
        tmp.seek(0)
        storage.salvar(tmp, rel)
    return "novo"


def _baixa_anexos(spec, dataset, recorte, siglas, job_id, documento_id) -> tuple[int, int, list, int]:
    """Baixa os anexos do periodo. Devolve (novos, falhas, motivos das
    primeiras, pendentes).

    Falha = o coletor nao conseguiu listar os anexos de um processo ({'falha':
    ...}) ou o anexo nao veio (erro que nao e 404/410 depois de 3 tentativas,
    pagina no lugar do arquivo, grande demais). Antes so ia para o log e o
    anexo faltava para sempre. Pendente = falha que vale repetir na proxima
    coleta (rede, servidor, pagina de erro); acesso negado (4xx), acima do teto
    e destino bloqueado sao definitivas (so aparecem no motivo)."""
    n_ok = n_falhas = n_pendentes = 0
    motivos: list[str] = []
    seen: dict = {}

    def _falhou(msg: str, definitiva: bool = False) -> None:
        nonlocal n_falhas, n_pendentes
        n_falhas += 1
        n_pendentes += not definitiva
        if len(motivos) < 10:
            motivos.append(msg[:300])

    for d in spec.iter_docs(recorte, siglas):
        # loop longo (centenas de anexos, horas): cancelar no painel para aqui
        if _job_cancelado(job_id):
            raise _Cancelado()
        _batimento(job_id, documento_id)
        if "falha" in d:
            log.warning("%s: %s", dataset, d["falha"])
            _falhou(str(d["falha"]), definitiva=bool(d.get("definitiva")))
            continue
        resultado = None
        # ate 3 tentativas: o servidor as vezes fecha a conexao no meio do arquivo
        for tentativa in range(1, 4):
            try:
                resultado = _baixa_anexo(dataset, d, seen)
                break
            except SoftTimeLimitExceeded:
                raise
            except (_AnexoInvalido, rede.DestinoBloqueado) as exc:
                log.warning("Anexo %s: %s", d.get("url"), exc)
                _falhou(f"{d.get('nome')}: {exc}",
                        definitiva=isinstance(exc, rede.DestinoBloqueado) or exc.definitiva)
                break
            except Exception as exc:
                if tentativa == 3:
                    log.exception("Anexo %s falhou apos 3 tentativas", d.get("url"))
                    _falhou(f"{d.get('nome')}: {motivo_legivel(exc)}")
                else:
                    log.warning("Anexo %s falhou (tentativa %d/3); repetindo", d.get("url"), tentativa)
                    time.sleep(config.DOWNLOAD_DELAY_SECONDS * tentativa * 2)
        n_ok += resultado == "novo"
        if resultado != "existe":  # so espera depois de ir ao site
            time.sleep(config.DOWNLOAD_DELAY_SECONDS)
    return n_ok, n_falhas, motivos, n_pendentes


def _continua_depois(payload: dict, job_id, documento_id, o_que: str) -> None:
    """Passou do tempo limite da tarefa: continua numa tarefa NOVA (o que ja foi
    baixado e pulado). Depois de MAX_CONTINUACOES vezes, desiste com o motivo."""
    n = int(payload.get("continuacao") or 0) + 1
    erro = None
    if n > config.MAX_CONTINUACOES:
        erro = f"Passou do tempo limite da tarefa {config.MAX_CONTINUACOES} vezes seguidas baixando {o_que}"
    else:
        try:
            fetch_dataset_mes.apply_async(args=[dict(payload, continuacao=n)],
                                          task_id=_id_tarefa(job_id, "mes", documento_id, "cont", n))
            log.warning("Documento %s: tempo da tarefa esgotado em %s — continua numa tarefa nova (%d/%d)",
                        documento_id, o_que, n, config.MAX_CONTINUACOES)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            log.exception("Falha ao enfileirar a continuacao de %s", documento_id)
            erro = "Não consegui pôr na fila a continuação da coleta"
    if erro:
        with SessionLocal() as s:
            _fecha_documento(s, documento_id, job_id, status_download=DownloadStatus.FAILED, erro=erro)


def _texto_acima_do_limite(limite: int) -> str:
    return f"arquivo maior que o limite de {limite // (1024 * 1024)} MB (ARQUIVO_MAX_BYTES)"


class ArquivoGrande(ValueError):
    """O arquivo passou de ARQUIVO_MAX_BYTES: o download para (nao adianta
    tentar de novo)."""


def _stream_to_tmp(client: httpx.Client, url: str, tmp, sha) -> tuple[int, bytes, bool]:
    """Baixa `url` em tmp. Devolve (tamanho, primeiros bytes, magic_truncado).
    Passou de ARQUIVO_MAX_BYTES -> ArquivoGrande (antes um arquivo enorme, ou
    que nunca termina, enchia o disco)."""
    size = 0
    first = b""
    truncated = False
    limite = config.ARQUIVO_MAX_BYTES
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        dito = (getattr(resp, "headers", None) or {}).get("content-length", "")
        if dito.isdigit() and int(dito) > limite:
            raise ArquivoGrande(_texto_acima_do_limite(limite))
        for chunk in resp.iter_bytes(256 * 1024):
            if size + len(chunk) > limite:
                raise ArquivoGrande(_texto_acima_do_limite(limite))
            if len(first) < len(PDF_MAGIC):
                first += chunk[: len(PDF_MAGIC) - len(first)]
                if len(first) >= len(PDF_MAGIC) and not (
                    first == PDF_MAGIC or first.startswith(ZIP_MAGIC) or first.startswith(RAR_MAGIC[:5])
                ):
                    truncated = True
                    break
            sha.update(chunk)
            tmp.write(chunk)
            size += len(chunk)
    return size, first, truncated


# ---------- modo "arquivo" da coleta generica: guarda o que vier ----------

_EXT_POR_TIPO = {
    "text/csv": ".csv", "application/csv": ".csv", "text/tab-separated-values": ".tsv",
    "application/json": ".json", "application/geo+json": ".geojson", "text/plain": ".txt",
    "application/xml": ".xml", "text/xml": ".xml", "application/vnd.ms-excel": ".xls",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.google-earth.kml+xml": ".kml", "application/vnd.google-earth.kmz": ".kmz",
    "application/gzip": ".gz", "application/x-gzip": ".gz", "application/geopackage+sqlite3": ".gpkg",
}
# extensao do endereco que diz como a pagina e gerada, nao o que o arquivo e
_EXT_DE_PAGINA = {".php", ".asp", ".aspx", ".ashx", ".jsp", ".do", ".cgi", ".html", ".htm"}


def _fonte_de_arquivo(sec):
    """A configuracao da fonte, se ela e uma coleta no modo "arquivo" (guardar
    o arquivo como veio); senao None. Quem decide e a fonte, nao a mensagem na
    fila: "refazer falhas" e reentregas caem no mesmo caminho."""
    if sec is None or sec.tipo != "coleta" or (sec.coleta or {}).get("modo") != "arquivo":
        return None
    try:
        return coleta.ColetaConfig(**sec.coleta)
    except ValueError:
        return None


def _stream_livre(cfg, url: str, tmp):
    """Baixa `url` em tmp como vier, com os cabecalhos da fonte. Devolve
    (tamanho, primeiros bytes, sha, content-type, content-disposition)."""
    limite = config.ARQUIVO_MAX_BYTES
    sha = hashlib.sha256()
    size, first = 0, b""
    with coleta.cliente(cfg, url) as c, c.stream("GET", url) as resp:
        resp.raise_for_status()
        dito = resp.headers.get("content-length", "")
        if dito.isdigit() and int(dito) > limite:
            raise ArquivoGrande(_texto_acima_do_limite(limite))
        for chunk in resp.iter_bytes(256 * 1024):
            if size + len(chunk) > limite:
                raise ArquivoGrande(_texto_acima_do_limite(limite))
            if len(first) < 2048:
                first += chunk[: 2048 - len(first)]
            sha.update(chunk)
            tmp.write(chunk)
            size += len(chunk)
        return size, first, sha, resp.headers.get("content-type", ""), resp.headers.get("content-disposition", "")


def _nome_da_disposicao(valor: str) -> str:
    """O nome de arquivo de um Content-Disposition (filename*= tem preferencia)."""
    m = re.search(r"filename\*\s*=\s*([\w-]*)'[^']*'([^;]+)", valor or "", re.I)
    if m:
        try:
            return unquote(m.group(2).strip().strip('"'), encoding=m.group(1) or "utf-8", errors="replace")
        except LookupError:
            return unquote(m.group(2).strip().strip('"'))
    m = re.search(r'filename\s*=\s*(?:"([^"]*)"|([^;]+))', valor or "", re.I)
    return (m.group(1) or m.group(2) or "").strip() if m else ""


def _caminho_livre(sigla: str, url: str, tmp, primeiros: bytes, tipo_http: str, disposicao: str) -> str:
    """bucket/<sigla>/<ano>/<nome>__<tag><ext>. O nome vem do site
    (Content-Disposition) ou do endereco; a extensao, do conteudo quando da
    para reconhecer, senao do nome, senao do tipo informado. A tag (hash do
    endereco) da um caminho por endereco."""
    nome = _nome_da_disposicao(disposicao) or unquote(urlparse(url).path).rstrip("/").rsplit("/", 1)[-1]
    nome = re.sub(r"[^A-Za-z0-9._-]+", "_", nome.replace("\\", "/").rsplit("/", 1)[-1]).strip("._")
    stem, ext = os.path.splitext(nome)
    ext = ext.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        stem, ext = nome, ""
    detectada = _extensao_do_conteudo(tmp, primeiros) or (".gz" if primeiros.startswith(b"\x1f\x8b") else None)
    tmp.seek(0)
    if detectada and ext not in _MESMO_TIPO.get(detectada, {detectada}):
        if ext and ext not in _EXT_DE_PAGINA:
            stem += ext  # "relatorio.v2" continua no nome
        ext = detectada
    elif not detectada and (not ext or ext in _EXT_DE_PAGINA):
        ext = _EXT_POR_TIPO.get((tipo_http or "").split(";")[0].strip().lower(), ".bin")
    stem = stem[:100].rstrip("._-") or "arquivo"
    ano = _ano_do_documento(url, stem)
    if ano == "unknown":
        ano = f"{datetime.now(timezone.utc):%Y}"
    tag = hashlib.sha256(url.encode()).hexdigest()[:8]
    return f"{config.MINIO_BUCKET}/{sigla.lower()}/{ano}/{stem}__{tag}{ext}"


def _stream_https_se_preciso(client: httpx.Client, url: str, tmp):
    """Como _stream_to_tmp, mas se o http:// nao conecta (timeout/erro de conexao)
    tenta o mesmo endereco em https:// — ha sites (ex.: saude.pa.gov.br) que so
    respondem em https. Devolve (tamanho, primeiros bytes, magic_truncado, sha)."""
    url = http_client.prefere_https(url)
    alvos = [url]
    if url.startswith("http://"):
        alvos.append("https://" + url[len("http://"):])
    for i, alvo in enumerate(alvos):
        sha = hashlib.sha256()
        tmp.seek(0)
        tmp.truncate(0)
        try:
            res = (*_stream_to_tmp(client, alvo, tmp, sha), sha)
            if i > 0:
                http_client.HOSTS_SO_HTTPS.add(http_client._host(url))
            return res
        except (httpx.ConnectTimeout, httpx.ConnectError):
            if i == len(alvos) - 1:
                raise
            log.info("%s nao conectou em http — tentando https", url)


def _baixa_documento(url: str, base_url: str | None, tmp):
    """Download de um documento dos portais (PDF/ZIP): https se o http nao
    conecta e, num erro 4xx, o mesmo caminho no site-base da fonte. Devolve
    (tamanho, primeiros bytes, magic_truncado, sha)."""
    with http_client.new_client() as c:
        try:
            return _stream_https_se_preciso(c, url, tmp)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            alt = _fallback_url(url, base_url) if 400 <= code < 500 else None
            if alt is None:
                raise
            log.info("HTTP %d — tentando mesmo path no host-base: %s", code, alt)
            tmp.seek(0)
            tmp.truncate(0)
            sha = hashlib.sha256()
            size, first, truncated_magic = _stream_to_tmp(c, alt, tmp, sha)
            return size, first, truncated_magic, sha


class _Cancelado(Exception):
    """O usuario cancelou o job no meio de uma coleta longa."""


_INICIO_DE_FORMULA = ("=", "+", "-", "@", "\t", "\r")
_NUMERO = re.compile(r"[+-]?(?:\d[\d.,]*|[.,]\d+)(?:[eE][+-]?\d+)?%?")


def celula_segura(valor):
    """Texto que o Excel/LibreOffice executaria como formula ao abrir o CSV
    (=, +, -, @, tab, CR no inicio — ex.: =HYPERLINK(...) vindo de um site)
    ganha um ' na frente. Numeros ('-1.500,00', '+5') e tracos ('-') ficam
    como estao: nao sao formula e o dado nao muda."""
    if (isinstance(valor, str) and valor.startswith(_INICIO_DE_FORMULA)
            and not _NUMERO.fullmatch(valor.strip()) and valor.strip("- ")):
        return "'" + valor
    return valor


def _linhas_para_csv(linhas, tmp, job_id: uuid.UUID, documento_id=None) -> tuple[int, int]:
    """Grava `linhas` (dicts) como CSV UTF-8 com BOM no arquivo binario `tmp`.

    As colunas sao a UNIAO de todas as linhas, na ordem em que aparecem (um
    campo que so surge na linha 5.000 nao e mais descartado). Como o
    cabecalho so e conhecido no fim, as linhas passam antes por um arquivo
    temporario (uma linha JSON cada). Cancelamento e atividade (batimento)
    a cada 2000 linhas. Texto com cara de formula e escapado (celula_segura),
    tambem nos nomes de coluna. Devolve (total_de_linhas, total_de_colunas)."""
    colunas: list[str] = []
    conhecidas: set[str] = set()
    total = 0
    with tempfile.TemporaryFile("w+", encoding="utf-8") as brutas:
        for linha in linhas:
            brutas.write(json.dumps(linha, ensure_ascii=False, default=str) + "\n")
            total += 1
            for k in linha:
                if k not in conhecidas:
                    conhecidas.add(k)
                    colunas.append(k)
            if total % 2000 == 0:
                if _job_cancelado(job_id):
                    raise _Cancelado()
                _batimento(job_id, documento_id)
        if total == 0:
            return 0, 0
        brutas.seek(0)
        texto = io.TextIOWrapper(tmp, encoding="utf-8-sig", newline="", write_through=True)
        w = csv.writer(texto)
        w.writerow([celula_segura(c) for c in colunas])
        for ln in brutas:
            linha = json.loads(ln)
            w.writerow([celula_segura(linha.get(c, "")) for c in colunas])
        texto.flush()
        texto.detach()  # solta o wrapper sem fechar `tmp`
    return total, len(colunas)


def _sha_e_tamanho(tmp) -> tuple[str, int]:
    tmp.seek(0)
    sha = hashlib.sha256()
    for chunk in iter(lambda: tmp.read(256 * 1024), b""):
        sha.update(chunk)
    size = tmp.tell()
    tmp.seek(0)
    return sha.hexdigest(), size


def _publica_arquivo(tmp, path: str, size: int, content_type: str) -> None:
    """Grava na pasta de arquivos (unica copia) + Drive, se ligado (best-effort)."""
    key = storage.chave(path)
    storage.salvar(tmp, key)
    drive.upload_file(tmp, key, content_type)


# ---------- tasks ----------


def _de_outra_tarefa(session, url: str, job_id: uuid.UUID) -> bool:
    """True se o documento ja existia por uma tarefa ANTERIOR (nao conta o que a
    propria tarefa acabou de achar numa outra pagina)."""
    outro = session.execute(
        select(Documento.job_id).where(Documento.url_origem == url)
    ).scalar_one_or_none()
    return outro is not None and outro != job_id


def _payload_download(url, job_id, secretaria_id, documento_id) -> dict:
    return {"url": url, "job_id": str(job_id), "secretaria_id": str(secretaria_id),
            "documento_id": str(documento_id)}


def _payload_discover(url, job_id, secretaria_id, depth, force, max_depth, render=False) -> dict:
    return {"url": url, "job_id": str(job_id), "secretaria_id": str(secretaria_id), "depth": depth,
            "max_depth": max_depth, "render": render, "force": force}


@celery.task(
    base=DeadLetterTask,
    bind=True,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=config.RETRY_BASE_SECONDS,
    retry_backoff_max=3600,
    retry_jitter=True,
    max_retries=config.MAX_RETRIES,
)
def discover_page(self, payload: dict):
    url = payload["url"]
    job_id = uuid.UUID(payload["job_id"])
    secretaria_id = uuid.UUID(payload["secretaria_id"])
    depth = int(payload.get("depth", 0))
    max_depth = int(payload.get("max_depth", config.DISCOVERY_MAX_DEPTH))
    force = bool(payload.get("force", False))
    unidade = self.request.id
    if _job_cancelado(job_id):
        log.info("Job %s cancelado — descartando %s", job_id, url)
        return
    if _ja_feita(job_id, unidade):
        return  # reentrega: a pagina ja tinha sido lida e gravada
    _batimento(job_id)
    log.info("Discovery %s (depth=%d/%d)", url, depth, max_depth)

    try:
        html = http_client.fetch_html(url, force_render=bool(payload.get("render", False)))
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if 400 <= code < 500 and code not in (408, 429):
            log.warning("Pagina %d terminal: %s", code, url)
            with SessionLocal() as s:
                finish_task_unit(s, job_id, unidade)
            return
        raise
    with SessionLocal() as s:
        pdf_filtro = s.execute(
            select(Secretaria.pdf_filtro).where(Secretaria.id == secretaria_id)
        ).scalar_one_or_none()
    docs, pages = extract_links(url, html, pdf_filtro)
    # sites montados por JavaScript: os arquivos do Drive ficam dentro dos .js
    docs += [normalize_url(u) for u in spa_js.documentos_do_drive(url, html)]

    filhos = []
    n_docs = n_paginas = ja_existiam = 0
    with SessionLocal() as s:
        if not _trava_job_ativo(s, job_id):
            log.info("Job %s nao esta mais em andamento — nada gravado de %s", job_id, url)
            return
        for doc_url in dict.fromkeys(docs):
            doc_id = s.execute(
                pg_insert(Documento)
                .values(
                    secretaria_id=secretaria_id,
                    job_id=job_id,
                    url_origem=doc_url,
                    status_download=DownloadStatus.PENDING,
                )
                .on_conflict_do_nothing(index_elements=["url_origem"])
                .returning(Documento.id)
            ).scalar_one_or_none()
            if doc_id is None and force:
                # created_at = agora: senao o reconciliador ve o doc re-enfileirado
                # como orfao antigo (>DOC_ORPHAN_HOURS) e o mata no meio da fila.
                # So o que e de OUTRO job e nao esta em andamento: o mesmo PDF citado
                # por duas paginas deste job contava duas vezes (job nunca concluia)
                doc_id = s.execute(
                    update(Documento)
                    .where(Documento.url_origem == doc_url,
                           Documento.job_id.is_distinct_from(job_id),
                           Documento.status_download != DownloadStatus.PENDING)
                    .values(job_id=job_id, status_download=DownloadStatus.PENDING,
                            created_at=func.now())
                    .returning(Documento.id)
                ).scalar_one_or_none()
            if doc_id is None:
                if _de_outra_tarefa(s, doc_url, job_id):
                    ja_existiam += 1
                continue
            _inc_pending(s, job_id)
            n_docs += 1
            filhos.append(_filho("download_document", _id_tarefa(job_id, "doc", doc_id),
                                 _payload_download(doc_url, job_id, secretaria_id, doc_id), doc_id))
        if ja_existiam:
            s.execute(
                update(ScrapingJob).where(ScrapingJob.id == job_id)
                .values(ja_existiam=ScrapingJob.ja_existiam + ja_existiam)
            )

        if n_docs:
            s.execute(
                update(ScrapingJob)
                .where(ScrapingJob.id == job_id)
                .values(total_pdfs_encontrados=ScrapingJob.total_pdfs_encontrados + n_docs)
            )

        if depth < max_depth:
            for page_url in pages:
                if not _claim_page(s, page_url, job_id, force):
                    continue
                _inc_pending(s, job_id)
                n_paginas += 1
                filhos.append(_filho("discover_page", _id_tarefa(job_id, "pag", _page_key(page_url)),
                                     _payload_discover(page_url, job_id, secretaria_id, depth + 1, force,
                                                       max_depth)))

        _marca_lida(s, url, job_id)  # a pagina foi lida agora
        # grava o resultado, as filhas a publicar e desconta esta unidade (commit)
        finish_task_unit(s, job_id, unidade, filhos)
    _publica_filhos(job_id, unidade, filhos)

    log.info("Discovery %s -> %d pdfs, %d paginas", url, n_docs, n_paginas)
    time.sleep(config.DISCOVERY_DELAY_SECONDS)


@celery.task(
    base=DeadLetterTask,
    bind=True,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=config.RETRY_BASE_SECONDS,
    retry_backoff_max=3600,
    retry_jitter=True,
    max_retries=config.MAX_RETRIES,
)
def download_document(self, payload: dict):
    url = payload["url"]
    job_id = uuid.UUID(payload["job_id"])
    documento_id = uuid.UUID(payload["documento_id"])

    if _job_cancelado(job_id):
        log.info("Job %s cancelado — descartando download %s", job_id, url)
        return

    with SessionLocal() as s:
        doc = s.get(Documento, documento_id)
        if doc is None:
            log.error("Documento %s nao encontrado", documento_id)
            finish_task_unit(s, job_id, self.request.id)
            return
        if doc.status_download == DownloadStatus.SUCCESS:
            # reentrega de uma task que ja concluiu: a pendencia ja foi descontada
            log.info("Documento ja baixado: %s", url)
            _conclui_se_drenou(s, job_id)
            return
        sec = s.get(Secretaria, doc.secretaria_id)
        base_url = sec.url_base if sec else None
        sigla = sec.sigla if sec else "unknown"
        livre = _fonte_de_arquivo(sec)  # coleta no modo "arquivo": aceita qualquer tipo
        doc_secretaria_id = doc.secretaria_id
        # re-download (force) de um doc que ja gravou o proprio arquivo: mantem o
        # caminho. Docs dedup (hash NULL) apontam pro arquivo de OUTRO doc — nao
        # podem reusar o caminho, senao sobrescreveriam o arquivo alheio.
        caminho_proprio = (
            doc.minio_path
            if doc.minio_path and (doc.hash_sha256 or doc.minio_path == _minio_path(sigla, url))
            else None
        )
        tam_anterior, baixado_em, hash_anterior = doc.tamanho_bytes, doc.downloaded_at, doc.hash_sha256
    _batimento(documento_id=documento_id, intervalo_s=0)  # comecou: nao e orfao

    # ---- atalhos: nao baixa de novo o que ja esta guardado ----
    if _ja_guardado(
        url, documento_id, job_id, sigla, caminho_proprio, tam_anterior, baixado_em
    ):
        return

    sha = hashlib.sha256()
    size = 0
    first = b""
    truncated_magic = False
    tipo_http = disposicao = ""
    with tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES) as tmp:
        try:
            if livre is not None:
                size, first, sha, tipo_http, disposicao = _stream_livre(livre, url, tmp)
            else:
                size, first, truncated_magic, sha = _baixa_documento(url, base_url, tmp)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if 400 <= code < 500 and code not in (408, 429):
                with SessionLocal() as s:
                    _fecha_documento(
                        s, documento_id, job_id, status_download=DownloadStatus.FAILED,
                        erro=f"{ERRO_LINK_QUEBRADO} (HTTP {code})",
                    )
                log.warning("Download %d terminal (link quebrado): %s", code, url)
                return
            raise
        except (ArquivoGrande, rede.DestinoBloqueado) as exc:
            # terminal: tentar de novo nao muda nada (nem vai para a fila de erros)
            with SessionLocal() as s:
                _fecha_documento(s, documento_id, job_id, status_download=DownloadStatus.FAILED, erro=str(exc))
            log.warning("Download recusado (%s): %s", exc, url)
            return
        if livre is not None:
            motivo = None
            if not size:
                motivo = "o site devolveu um arquivo vazio"
            elif coleta.parece_pagina(first, tipo_http):
                motivo = ("o endereço devolveu uma página (HTML), não um arquivo — "
                          "pode ser tela de erro ou de login")
            if motivo:
                with SessionLocal() as s:
                    _fecha_documento(s, documento_id, job_id, magic_byte_valido=False,
                                     status_download=DownloadStatus.FAILED, erro=motivo)
                log.warning("Arquivo recusado (%s): %s", motivo, url)
                return
        elif truncated_magic or len(first) < len(PDF_MAGIC):
            with SessionLocal() as s:
                _fecha_documento(
                    s, documento_id, job_id,
                    magic_byte_valido=False, status_download=DownloadStatus.FAILED,
                    erro=f"{ERRO_NAO_PDF} (o link abre outro tipo de arquivo ou uma página)",
                )
            log.warning("Magic bytes invalidos (nao-PDF): %s", url)
            return

        tmp.flush()
        tmp.seek(0)
        digest = sha.hexdigest()

        with SessionLocal() as s:
            dupe = s.execute(
                select(Documento).where(
                    Documento.hash_sha256 == digest, Documento.id != documento_id
                )
            ).scalar_one_or_none()
            if dupe and dupe.secretaria_id == doc_secretaria_id:
                _fecha_documento(
                    s, documento_id, job_id,
                    # o conteudo agora e o do outro: o hash antigo (se o arquivo
                    # mudou) nao descreve mais este documento — senao um documento
                    # futuro com o conteudo antigo seria apontado para o arquivo errado
                    hash_sha256=None,
                    magic_byte_valido=True,
                    minio_path=dupe.minio_path,
                    tamanho_bytes=size,
                    status_download=DownloadStatus.SUCCESS,
                    downloaded_at=datetime.now(timezone.utc),
                )
                log.info("Binario duplicado de %s — reusa %s", url, dupe.minio_path)
                return
            # o arquivo mudou e outro documento (copia identica deduplicada) usa o
            # arquivo deste: o conteudo novo vai para um caminho proprio — antes ele
            # sobrescrevia o arquivo e o outro documento passava a mostrar este
            compartilhado = caminho_proprio is not None and hash_anterior != digest and s.execute(
                select(Documento.id).where(Documento.minio_path == caminho_proprio, Documento.id != documento_id)
                .limit(1)
            ).first() is not None
        # Mesmo binario ja existe em OUTRA fonte: grava copia propria na pasta
        # desta fonte (senao a pasta dela fica sem o arquivo). hash_sha256 e
        # UNIQUE global, entao a copia fica sem hash (o dono do hash e o outro).
        guarda_hash = dupe is None

        if caminho_proprio:
            path = caminho_proprio
        elif livre is not None:
            path = _caminho_livre(sigla, url, tmp, first, tipo_http, disposicao)
        else:
            path = _minio_path(sigla, url)
        if compartilhado:
            path = _caminho_com_versao(caminho_proprio, digest)

        ext = os.path.splitext(path)[1].lower()
        if livre is not None:
            tipo = _TIPOS.get(ext) or mimetypes.guess_type(path)[0] or "application/octet-stream"
        else:
            tipo = _TIPOS.get(ext, "application/pdf")
        tmp.seek(0)
        _publica_arquivo(tmp, path, size, tipo)

        with SessionLocal() as s:
            try:
                _fecha_documento(
                    s, documento_id, job_id,
                    hash_sha256=digest if guarda_hash else None,
                    minio_path=path,
                    tamanho_bytes=size,
                    magic_byte_valido=True,
                    status_download=DownloadStatus.SUCCESS,
                    downloaded_at=datetime.now(timezone.utc),
                )
            except IntegrityError:
                # Outro worker gravou o mesmo binario primeiro (UNIQUE hash_sha256):
                # vira dedup em vez de morrer na DLX.
                s.rollback()
                dupe = s.execute(
                    select(Documento).where(
                        Documento.hash_sha256 == digest, Documento.id != documento_id
                    )
                ).scalar_one_or_none()
                if dupe is None:
                    raise
                if dupe.secretaria_id != doc_secretaria_id:
                    # vencedor e de outra fonte: mantem a copia propria, sem hash
                    _fecha_documento(
                        s, documento_id, job_id, hash_sha256=None,
                        minio_path=path, tamanho_bytes=size, magic_byte_valido=True,
                        status_download=DownloadStatus.SUCCESS,
                        downloaded_at=datetime.now(timezone.utc),
                    )
                    log.info("Download ok %s (copia; hash pertence a outra fonte)", url)
                    return
                _fecha_documento(
                    s, documento_id, job_id,
                    hash_sha256=None,
                    magic_byte_valido=True,
                    minio_path=dupe.minio_path,
                    tamanho_bytes=size,
                    status_download=DownloadStatus.SUCCESS,
                    downloaded_at=datetime.now(timezone.utc),
                )
                if path != dupe.minio_path:
                    storage.remover(storage.chave(path))  # copia que sobrou da corrida
                log.info("Upload duplicado descartado — reusa %s", dupe.minio_path)
                return
        log.info("Download ok %s (%d bytes) -> %s", url, size, storage.chave(path))

    time.sleep(config.DOWNLOAD_DELAY_SECONDS)


@celery.task
def dispatch_scheduled():
    """Disparado pelo Celery Beat: cria um job por secretaria ativa."""
    with SessionLocal() as s:
        ativas = s.execute(
            select(Secretaria).where(
                Secretaria.is_ativa.is_(True), Secretaria.tipo == "crawl",
                Secretaria.agendada.is_(False),
            )
        ).scalars().all()
        ok = 0
        for sec in ativas:
            try:
                start_job_for_secretaria(s, sec, force_full_scrape=False)
                ok += 1
            except Exception:
                log.exception("Beat: falha ao disparar job para %s", sec.sigla)
        log.info("Beat: %d/%d jobs disparados", ok, len(ativas))
        coletas = s.execute(
            select(Secretaria).where(
                Secretaria.is_ativa.is_(True), Secretaria.tipo == "coleta",
                Secretaria.agendada.is_(False),
            )
        ).scalars().all()
        for sec in coletas:
            try:
                start_coleta_job(s, sec)
            except Exception:
                log.exception("Beat: falha ao disparar coleta de %s", sec.sigla)
    return ok


def _slot_agenda(agora_utc: datetime, hora: str) -> datetime:
    """Horario de HOJE (em UTC) da agenda `hora` (HH:MM no fuso configurado)."""
    off = timedelta(hours=config.AGENDA_UTC_OFFSET_HORAS)
    local = agora_utc + off
    h, m = (int(x) for x in hora.split(":"))
    return local.replace(hour=h, minute=m, second=0, microsecond=0) - off


@celery.task
def dispatch_agendadas(agora: str | None = None):
    """Beat (a cada 5 min): dispara as fontes que o usuario agendou no painel.

    Uma fonte roda quando o horario de hoje ja passou, nenhuma tarefa dela
    comecou desde esse horario e a agenda ja estava ligada nele — assim, se o
    computador estava desligado na hora, ela roda ao voltar (uma vez so)."""
    agora_utc = datetime.fromisoformat(agora) if agora else datetime.now(timezone.utc)
    disparadas = 0
    with SessionLocal() as s:
        fontes = s.execute(
            select(Secretaria).where(
                Secretaria.agendada.is_(True),
                Secretaria.is_ativa.is_(True),
                Secretaria.tipo.in_(("crawl", "coleta"))
                | (Secretaria.sigla == "IOEPA"),  # Diario Oficial: fonte "virtual"
            )
        ).scalars().all()
        for sec in fontes:
            slot = _slot_agenda(agora_utc, sec.agenda_hora or "06:00")
            if agora_utc < slot:
                continue  # ainda nao deu a hora de hoje
            if sec.agendada_em and sec.agendada_em > slot:
                continue  # agenda ligada depois do horario de hoje: comeca amanha
            # o job do Diario fica sob a fonte TRANSPARENCIA (tipo 'diario_oficial')
            filtro_job = (
                ScrapingJob.tipo == "diario_oficial"
                if sec.sigla == "IOEPA"
                else ScrapingJob.secretaria_id == sec.id
            )
            ja_rodou = s.execute(
                select(func.count(ScrapingJob.id)).where(filtro_job, ScrapingJob.started_at >= slot)
            ).scalar_one()
            if ja_rodou:
                continue
            try:
                if sec.sigla == "IOEPA":
                    # so o ano corrente; edicoes ja baixadas sao puladas (force = ignora o dedup do periodo)
                    ano = (agora_utc + timedelta(hours=config.AGENDA_UTC_OFFSET_HORAS)).year
                    start_dataset_job(s, "diario_oficial", ano, 1, ano, 12, None, force=True)
                elif sec.tipo == "coleta":
                    start_coleta_job(s, sec)
                else:
                    start_job_for_secretaria(s, sec, force_full_scrape=False)
                disparadas += 1
                log.info("Agenda: %s disparada (horario %s)", sec.sigla, sec.agenda_hora)
            except Exception:
                log.exception("Agenda: falha ao disparar %s", sec.sigla)
    return disparadas


@celery.task
def dispatch_datasets_scheduled(grupo: str):
    """Beat: coleta automatica de dados abertos.

    grupo 'diario'  -> AUTO_DIARIO_DATASETS (ano corrente; PDFs ja baixados sao pulados)
    grupo 'mensais' -> AUTO_MENSAIS_DATASETS (mes corrente + anterior, p/ pegar a
                       competencia que acabou de ser publicada)
    force=True: o dedup por (dataset x periodo) bloquearia a re-coleta; os arquivos
    ja existentes sao pulados e o CSV so e regravado se o conteudo mudou."""
    agora = datetime.now(timezone.utc)
    ano, mes = agora.year, agora.month
    ant_ano, ant_mes = (ano, mes - 1) if mes > 1 else (ano - 1, 12)
    slugs = (
        config.AUTO_DIARIO_DATASETS if grupo == "diario" else config.AUTO_MENSAIS_DATASETS
    )
    # convenios/licitacoes/diario nao filtram por sigla dos 5 orgaos
    sem_filtro = {"diario_oficial", "transf_voluntarias", "licitacoes", "bens_imoveis"}
    ok = 0
    with SessionLocal() as s:
        for slug in slugs:
            spec = transparencia.DATASETS.get(slug)
            if spec is None:
                log.warning("Auto: dataset desconhecido %r", slug)
                continue
            orgaos = None if slug in sem_filtro else (config.AUTO_ORGAOS or None)
            if spec.granularity == "mes":
                ini = (ant_ano, ant_mes)
            elif spec.granularity == "ano":
                ini = (ano, 1)
            else:
                ini = (ano, mes)
            try:
                start_dataset_job(
                    s, slug, ini[0], ini[1], ano, mes, orgaos, force=True,
                )
                ok += 1
            except Exception:
                log.exception("Auto: falha ao disparar %s", slug)
    log.info("Auto (%s): %d/%d datasets disparados", grupo, ok, len(slugs))
    return ok


_FIM_DA_FILA = {
    JobStatus.COMPLETED: "CONCLUIDA",
    JobStatus.FAILED: "FALHOU",
    JobStatus.CANCELLED: "CANCELADA",
}


@celery.task
def avancar_fila():
    """Beat (a cada minuto) + logo apos o painel enfileirar: roda a fila de
    coletas UMA por vez. Se a atual terminou, registra o resultado e dispara a
    proxima. Fica no worker-control (1 processo): nunca duas ao mesmo tempo."""
    agora = datetime.now(timezone.utc)
    with SessionLocal() as s:
        atual = s.execute(
            select(ColetaFila).where(ColetaFila.status == "RODANDO").order_by(ColetaFila.id).limit(1)
        ).scalar_one_or_none()
        if atual is not None:
            job = s.get(ScrapingJob, atual.job_id) if atual.job_id else None
            if job is not None and job.status == JobStatus.RUNNING:
                return "aguardando a coleta atual"
            atual.status = _FIM_DA_FILA.get(job.status, "FALHOU") if job else "FALHOU"
            atual.concluida_em = agora
            s.commit()
            log.info("Fila: item %d (%s) terminou: %s", atual.id, atual.dataset, atual.status)

        while True:
            prox = s.execute(
                select(ColetaFila).where(ColetaFila.status == "AGUARDANDO")
                .order_by(ColetaFila.id).limit(1)
            ).scalar_one_or_none()
            if prox is None:
                return "fila vazia"
            orgaos = json.loads(prox.orgaos_json) if prox.orgaos_json else None
            if transparencia.get_spec(prox.dataset) is None:
                prox.status, prox.concluida_em = "FALHOU", agora
                prox.erro = f"dataset desconhecido: {prox.dataset}"
                s.commit()
                continue
            try:
                job = start_dataset_job(
                    s, prox.dataset, prox.ano_ini, prox.mes_ini, prox.ano_fim, prox.mes_fim,
                    orgaos, prox.force,
                )
            except Exception as exc:
                # nao trava a fila: marca este item e tenta o seguinte
                s.rollback()
                log.exception("Fila: falha ao iniciar item %d (%s)", prox.id, prox.dataset)
                prox.status, prox.erro, prox.concluida_em = "FALHOU", str(exc)[:500], agora
                s.commit()
                continue
            prox.status, prox.job_id, prox.iniciada_em = "RODANDO", job.id, agora
            s.commit()
            log.info("Fila: item %d (%s) iniciado — job %s", prox.id, prox.dataset, job.id)
            return f"iniciado {prox.dataset}"


def marcar_como_avisados(session) -> int:
    """Ao ativar o aviso, o que ja foi coletado NAO entra no e-mail: so o que chegar depois."""
    r = session.execute(
        update(Documento)
        .where(Documento.status_download == DownloadStatus.SUCCESS, Documento.notificado_em.is_(None))
        .values(notificado_em=datetime.now(timezone.utc))
    )
    session.commit()
    return r.rowcount or 0


def novos_para_avisar(session, limite_lista: int = notificacoes.MAX_LISTA) -> tuple[list[dict], list[uuid.UUID]]:
    """Arquivos baixados e ainda nao avisados, de coletas ja encerradas (um aviso por
    coleta, nao um por arquivo). -> (grupos por fonte, ids de TODOS os incluidos)."""
    linhas = session.execute(
        select(Documento.id, Documento.minio_path, Documento.url_origem, Documento.tamanho_bytes, Secretaria.sigla)
        .join(Secretaria, Secretaria.id == Documento.secretaria_id)
        .join(ScrapingJob, ScrapingJob.id == Documento.job_id)
        .where(
            Documento.status_download == DownloadStatus.SUCCESS,
            Documento.notificado_em.is_(None),
            ScrapingJob.status != JobStatus.RUNNING,
        )
        .order_by(Secretaria.sigla, Documento.downloaded_at, Documento.url_origem)
    ).all()
    grupos: dict[str, dict] = {}
    for did, caminho, url, tam, sigla in linhas:
        g = grupos.setdefault(sigla, {"fonte": sigla, "itens": [], "total": 0})
        g["total"] += 1
        if len(g["itens"]) < limite_lista:
            nome = (caminho or url or "").rstrip("/").rsplit("/", 1)[-1] or str(did)
            g["itens"].append({"id": did, "nome": nome, "bytes": tam})
    return list(grupos.values()), [linha[0] for linha in linhas]


@celery.task
def avisar_novos():
    """Beat (5 min): manda UM e-mail com os arquivos novos (so se ativado no painel).
    Se o envio falhar, nada e marcado e a proxima rodada tenta de novo."""
    cfg = notificacoes.carregar()
    if not cfg["ativa"] or not cfg["destinatarios"] or not cfg["smtp_host"]:
        return "desativado"
    with SessionLocal() as s:
        grupos, ids = novos_para_avisar(s)
        if not ids:
            return "nada novo"
        assunto, texto, html = notificacoes.montar(grupos, cfg["url_painel"])
        try:
            notificacoes.enviar(cfg, assunto, texto, html)
        except Exception:
            log.exception("Aviso por e-mail falhou (tenta de novo em 5 min)")
            return "falhou"
        agora = datetime.now(timezone.utc)
        for i in range(0, len(ids), 5000):
            s.execute(update(Documento).where(Documento.id.in_(ids[i:i + 5000])).values(notificado_em=agora))
        s.commit()
        log.info("Aviso enviado: %d arquivo(s) de %s", len(ids), ", ".join(g["fonte"] for g in grupos))
        return f"avisou {len(ids)}"


@celery.task
def dispatch_dados_painel():
    """Beat (5 min): atualizacao automatica dos dados abertos marcada no painel.
    Poe os dados escolhidos na fila de coletas (uma por vez); quem ja esta na fila
    nao entra de novo."""
    cfg = auto_dados.carregar()
    agora = datetime.now(timezone.utc)
    vencidas = auto_dados.vencidas(cfg, agora)
    if not vencidas:
        return "nao e a hora"
    auto_dados.marcar_execucao(agora, vencidas)  # antes de enfileirar: nunca dispara duas vezes
    n = 0
    with SessionLocal() as s:
        na_fila = set(s.execute(
            select(ColetaFila.dataset).where(ColetaFila.status.in_(("AGUARDANDO", "RODANDO")))
        ).scalars())
        for slug in cfg["datasets"]:
            spec = transparencia.DATASETS.get(slug)
            if spec is None or slug in na_fila or auto_dados.freq_do(cfg, slug) not in vencidas:
                continue
            ai, mi, af, mf = auto_dados.periodo(spec.granularity, agora)
            s.add(ColetaFila(dataset=slug, ano_ini=ai, mes_ini=mi, ano_fim=af, mes_fim=mf, force=True))
            n += 1
        s.commit()
    log.info("Atualizacao automatica: %d dado(s) na fila", n)
    return n


def _reenvia_dead_letters_locais(limite: int = 200) -> int:
    """Dead letters gravadas no banco quando o RabbitMQ estava fora do ar voltam
    para a fila de erros (antes ficavam esquecidas na tabela)."""
    n = 0
    with SessionLocal() as s:
        linhas = s.execute(select(DeadLetter).order_by(DeadLetter.id).limit(limite)).scalars().all()
        for dl in linhas:
            try:
                payload = json.loads(dl.payload)
            except ValueError:
                payload = dl.payload
            if not broker.send_to_dead({"task": dl.task, "payload": payload}, dl.reason):
                break  # broker ainda fora: tenta na proxima rodada
            s.delete(dl)
            s.commit()
            n += 1
    return n


_ERRO_PARADO = json.dumps({"erro": "parou sem terminar (nenhuma atividade por muitas horas)"}, ensure_ascii=False)


@celery.task
def reconcile_stalled():
    """Fecha as janelas de trabalho orfao que o contador de pending nao cobre:

    - documentos PENDING sem atividade (task perdida entre commit e enqueue, ou
      mensagem descartada) -> FAILED + decrementa o pending do job;
    - jobs RUNNING sem atividade (unidades orfas de pagina, sem linha em
      documento) -> FAILED, para nao ficarem zumbis no painel.

    "Sem atividade" = nada aconteceu ha DOC_ORPHAN_HOURS/JOB_STALL_HOURS E as
    filas estao vazias (com fila cheia o item pode so estar esperando a vez —
    antes um Diario Oficial com milhares de PDFs na fila tinha documentos
    marcados como perdidos no meio). Passado ORPHAN_MAX_HOURS, vale mesmo com
    fila cheia; sem conseguir consultar as filas, so o teto vale.
    """
    now = datetime.now(timezone.utc)
    orphans = 0
    doc_cutoff = now - timedelta(hours=config.DOC_ORPHAN_HOURS)
    job_cutoff = now - timedelta(hours=config.JOB_STALL_HOURS)
    teto = now - timedelta(hours=config.ORPHAN_MAX_HOURS)
    filas = broker.queue_depths()
    filas_vazias = all(filas.get(q, -1) == 0 for q in (config.Q_DISCOVERY, config.Q_DOWNLOAD))
    doc_limite = doc_cutoff if filas_vazias else teto
    job_limite = job_cutoff if filas_vazias else teto

    with SessionLocal() as s:
        rows = s.execute(
            select(Documento.id, Documento.job_id)
            .where(
                Documento.status_download == DownloadStatus.PENDING,
                func.coalesce(Documento.atividade_em, Documento.created_at) < doc_limite,
            )
            .limit(500)
        ).all()
        for doc_id, job_id in rows:
            # condicional: se a task real fechou o doc nesse meio-tempo, nao
            # desconta de novo (evita contador negativo)
            fechado = s.execute(
                update(Documento)
                .where(Documento.id == doc_id, Documento.status_download == DownloadStatus.PENDING)
                .values(status_download=DownloadStatus.FAILED,
                        erro="Tarefa perdida (passou do tempo limite sem terminar)")
                .returning(Documento.id)
            ).scalar_one_or_none()
            if fechado is None:
                s.commit()
                continue
            finish_task_unit(s, job_id)
            orphans += 1

    with SessionLocal() as s:
        # Zumbi = RUNNING ha mais de JOB_STALL_HOURS E sem NENHUMA atividade
        # nesse periodo (documento criado/baixado/em andamento, pagina navegada,
        # unidade concluida, andamento do envio ao Drive). Antes a idade
        # bastava, e coletas longas legitimas (ex.: Diario Oficial desde 2008)
        # eram marcadas FAILED no meio do trabalho.
        doc_recente = (
            select(Documento.id)
            .where(
                Documento.job_id == ScrapingJob.id,
                (Documento.created_at >= job_limite) | (Documento.downloaded_at >= job_limite)
                | (Documento.atividade_em >= job_limite),
            )
            .exists()
        )
        pagina_recente = (
            select(CrawledPage.url_hash)
            .where(CrawledPage.job_id == ScrapingJob.id, CrawledPage.crawled_at >= job_limite)
            .exists()
        )
        contador_recente = (
            select(JobPending.job_id)
            .where(JobPending.job_id == ScrapingJob.id, JobPending.atividade_em >= job_limite)
            .exists()
        )
        stalled = s.execute(
            update(ScrapingJob)
            .where(
                ScrapingJob.status == JobStatus.RUNNING,
                ScrapingJob.started_at < job_limite,
                ~doc_recente,
                ~pagina_recente,
                ~contador_recente,
            )
            .values(status=JobStatus.FAILED, completed_at=now,
                    # o progresso do Drive fica; o da coleta (so o aviso de limite de
                    # paginas) da lugar ao motivo da falha
                    progresso_json=case(
                        (ScrapingJob.tipo == "coleta", _ERRO_PARADO),
                        else_=func.coalesce(ScrapingJob.progresso_json, _ERRO_PARADO),
                    ))
            .execution_options(synchronize_session=False)
        ).rowcount
        s.commit()

    with SessionLocal() as s:
        presas = s.execute(
            select(ScrapingJob.id).where(ScrapingJob.status == JobStatus.RUNNING, ScrapingJob.tipo == "refazer")
        ).scalars().all()
        _conclui_se_drenou(s, *presas)

    # faxina: marcadores de unidades e contagem de reentregas de jobs ja encerrados
    velho = now - timedelta(days=7)
    with SessionLocal() as s:
        encerrados = select(ScrapingJob.id).where(ScrapingJob.status != JobStatus.RUNNING)
        s.execute(delete(UnidadeFeita).where(UnidadeFeita.criada_em < velho,
                                             UnidadeFeita.job_id.in_(encerrados)))
        s.execute(delete(TarefaReentrega).where(TarefaReentrega.atualizada_em < velho))
        s.commit()

    reenviadas = 0
    try:
        reenviadas = _reenvia_dead_letters_locais()
    except Exception:
        log.exception("Falha ao reenviar dead letters locais")

    if orphans or stalled:
        log.warning(
            "Reconcile: %d documentos orfaos -> FAILED, %d jobs zumbis -> FAILED (filas: %s)",
            orphans, stalled, filas,
        )
    return {"orphans": orphans, "stalled_jobs": stalled, "dead_letters_reenviadas": reenviadas}


# ---------- folha de pagamento (API de dados abertos da transparencia) ----------

TRANSPARENCIA_SIGLA = "TRANSPARENCIA"
TRANSPARENCIA_URL = "https://www.sistemas.pa.gov.br/portaltransparencia/"


def get_or_create_transparencia(session) -> Secretaria:
    """Fonte virtual dos documentos de folha — aparece como uma secretaria
    (tipo 'api'), entao filtros e painel funcionam sem mudanca."""
    sec = session.execute(
        select(Secretaria).where(Secretaria.sigla == TRANSPARENCIA_SIGLA)
    ).scalar_one_or_none()
    if sec is None:
        sec = Secretaria(
            sigla=TRANSPARENCIA_SIGLA,
            url_base=TRANSPARENCIA_URL,
            is_ativa=True,
            tipo="api",
        )
        session.add(sec)
        session.commit()
    return sec


def start_dataset_job(
    session, dataset: str, ano_ini: int, mes_ini: int, ano_fim: int, mes_fim: int,
    orgaos: list[str] | None, force: bool = False,
) -> ScrapingJob:
    """Cria job de coleta num dataset da transparencia e enfileira a
    enumeracao dos meses no intervalo."""
    sec = get_or_create_transparencia(session)
    job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING, tipo=dataset)
    session.add(job)
    session.flush()
    session.add(JobPending(job_id=job.id, pending=1))
    session.commit()
    try:
        discover_dataset.apply_async(args=[{
            "job_id": str(job.id),
            "secretaria_id": str(sec.id),
            "dataset": dataset,
            "ano_ini": ano_ini, "mes_ini": mes_ini,
            "ano_fim": ano_fim, "mes_fim": mes_fim,
            "orgaos": orgaos,
            "force": force,
        }])
    except Exception:
        log.exception("Falha ao enfileirar discover_dataset do job %s", job.id)
        session.execute(
            update(ScrapingJob)
            .where(ScrapingJob.id == job.id)
            .values(status=JobStatus.FAILED, completed_at=datetime.now(timezone.utc))
        )
        session.commit()
        raise
    return job


MESES_RECENTES = 3  # "sem dados" desta janela e refeito mesmo sem 'recoletar'


def _recorte_recente(recorte: dict, hoje: datetime | None = None) -> bool:
    """O periodo termina nos ultimos MESES_RECENTES meses (ou depois), ou nao
    tem periodo (retrato do momento): o orgao ainda pode publicar/atualizar."""
    hoje = hoje or datetime.now(timezone.utc)
    n = hoje.year * 12 + hoje.month - 1 - MESES_RECENTES
    limite = (n // 12, n % 12 + 1)
    if "ano_fim" in recorte:
        fim = (int(recorte["ano_fim"]), int(recorte.get("mes_fim") or 12))
    elif "ano" in recorte:
        fim = (int(recorte["ano"]), int(recorte.get("mes") or 12))
    else:
        return True  # snapshot
    return fim >= limite


@celery.task(
    base=DeadLetterTask,
    bind=True,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=config.RETRY_BASE_SECONDS,
    retry_backoff_max=3600,
    retry_jitter=True,
    max_retries=config.MAX_RETRIES,
)
def discover_dataset(self, payload: dict):
    """Enumera os meses publicados do dataset no intervalo; cada um vira
    um documento (CSV unico por competencia)."""
    dataset = payload["dataset"]
    spec = transparencia.DATASETS[dataset]
    job_id = uuid.UUID(payload["job_id"])
    secretaria_id = uuid.UUID(payload["secretaria_id"])
    orgaos = payload.get("orgaos")
    force = bool(payload.get("force"))
    ini = (int(payload["ano_ini"]), int(payload["mes_ini"]))
    fim = (int(payload["ano_fim"]), int(payload["mes_fim"]))
    unidade = self.request.id

    if _job_cancelado(job_id):
        log.info("Job %s cancelado — descoberta de %s descartada", job_id, dataset)
        return
    if _ja_feita(job_id, unidade):
        return  # reentrega: as unidades ja foram gravadas
    _batimento(job_id)

    recortes = transparencia.build_recortes(spec, ini, fim)

    # Unidade = (recorte, orgao). Selecao explicita => 1 doc por orgao.
    # "todos" => expande para cada orgao do periodo (1 arquivo por sigla).
    # Excecao: dataset 'range' e sempre um recorte unico (a API nao filtra
    # e cada orgao custaria uma varredura completa) — a selecao inteira vai
    # numa unica unidade ("A+B+C") e o fetch filtra client-side.
    sel = [str(s).upper() for s in orgaos] if orgaos else None

    def _labels(recorte: dict) -> list[str]:
        """Traduz a selecao pro rotulo do dataset (sigla vs nome oficial)."""
        try:
            canon = transparencia._sigla_canon()  # uma vez, nao por orgao
            mapa = {
                transparencia.orgao_slug(g["sigla"], canon): g["sigla"]
                for g in spec.list_orgaos(
                    recorte.get("ano", ini[0]), recorte.get("mes") or 0
                )
            }
            return [mapa.get(transparencia.orgao_slug(s, canon), s) for s in sel]
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            return list(sel)

    units: list[tuple[dict, Optional[str]]] = []
    for recorte in recortes:
        if spec.granularity == "range":
            units.append(
                (recorte, "+".join(_labels(recorte)) if sel else None)
            )
            continue
        if sel:
            units += [(recorte, s) for s in _labels(recorte)]
            continue
        try:
            orgs = spec.list_orgaos(recorte.get("ano", ini[0]), recorte.get("mes") or 0)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            orgs = []
        if orgs:
            units += [(recorte, g["sigla"]) for g in orgs]
        else:
            units.append((recorte, None))

    log.info(
        "Dataset %s job %s: %d unidades (%s) no intervalo %s..%s",
        dataset, job_id, len(units), spec.granularity, ini, fim,
    )

    filhos = []
    with SessionLocal() as s:
        if not _trava_job_ativo(s, job_id):
            log.info("Job %s nao esta mais em andamento — enumeracao de %s descartada", job_id, dataset)
            return
        for recorte, orgao in units:
            url = transparencia.synthetic_url(dataset, recorte, orgao)
            doc_id = s.execute(
                pg_insert(Documento)
                .values(
                    secretaria_id=secretaria_id,
                    job_id=job_id,
                    url_origem=url,
                    status_download=DownloadStatus.PENDING,
                )
                .on_conflict_do_nothing(index_elements=["url_origem"])
                .returning(Documento.id)
            ).scalar_one_or_none()
            if doc_id is None:
                # ja coletada antes: com 'recoletar' refaz tudo; sem ele, refaz o
                # que falhou e o "sem dados" de periodo recente/sem periodo (o
                # orgao pode publicar depois; antes ficava pulado para sempre).
                # Nunca reassume unidade em andamento (de outro job): contaria
                # duas vezes. created_at = agora (ver discover_page).
                refazer = (Documento.url_origem == url) & (Documento.status_download != DownloadStatus.PENDING)
                if not force:
                    situacoes = [DownloadStatus.FAILED]
                    if _recorte_recente(recorte):
                        situacoes.append(DownloadStatus.SEM_DADOS)
                    # planilha ja gravada com anexos que falharam de passagem: refaz por eles
                    refazer = refazer & (Documento.status_download.in_(situacoes)
                                         | Documento.anexos_pendentes.is_(True))
                doc_id = s.execute(
                    update(Documento)
                    .where(refazer)
                    .values(job_id=job_id, status_download=DownloadStatus.PENDING,
                            created_at=func.now())
                    .returning(Documento.id)
                ).scalar_one_or_none()
            if doc_id is None:
                continue
            _inc_pending(s, job_id)
            filhos.append(_filho(
                "fetch_dataset_mes", _id_tarefa(job_id, "mes", doc_id),
                {"documento_id": str(doc_id), "job_id": str(job_id),
                 "dataset": dataset, "recorte": recorte, "orgao": orgao},
                doc_id,
            ))

        if filhos:
            s.execute(
                update(ScrapingJob)
                .where(ScrapingJob.id == job_id)
                .values(total_pdfs_encontrados=ScrapingJob.total_pdfs_encontrados + len(filhos))
            )
        finish_task_unit(s, job_id, unidade, filhos)
    _publica_filhos(job_id, unidade, filhos)


@celery.task(
    base=DeadLetterTask,
    bind=True,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=config.RETRY_BASE_SECONDS,
    retry_backoff_max=3600,
    retry_jitter=True,
    max_retries=config.MAX_RETRIES,
)
def fetch_dataset_mes(self, payload: dict):
    """Coleta um mes do dataset na API da transparencia e grava um CSV
    unico em MinIO + downloads/<dataset>/ano/mes/."""
    dataset = payload["dataset"]
    spec = transparencia.DATASETS[dataset]
    job_id = uuid.UUID(payload["job_id"])
    documento_id = uuid.UUID(payload["documento_id"])
    recorte = {k: int(v) for k, v in payload.get("recorte", {}).items()}
    # rotulo do orgao — simples ou "A+B+C" (range com selecao); None = todos
    orgao = payload.get("orgao")
    siglas = orgao.split("+") if orgao else None
    rotulo = transparencia.recorte_label(recorte)

    if _job_cancelado(job_id):
        log.info("Job %s cancelado — coleta %s %s descartada", job_id, dataset, rotulo)
        return

    with SessionLocal() as s:
        doc = s.get(Documento, documento_id)
        if doc is None:
            finish_task_unit(s, job_id, self.request.id)
            return
        if doc.status_download == DownloadStatus.SUCCESS:
            _conclui_se_drenou(s, job_id)
            return  # reentrega de task ja concluida: pendencia ja descontada
        hash_anterior, caminho_anterior = doc.hash_sha256, doc.minio_path
    _batimento(documento_id=documento_id, intervalo_s=0)  # comecou: nao e orfao
    inicio = time.monotonic()

    # Anexos por orgao (datasets que publicam documentos — ex.: termo/plano de
    # trabalho dos convenios, editais do PNCP). Independe do dedup do CSV —
    # roda antes, pois cada um vai pra <SIGLA>/<dataset>/documentos/.
    falhas = list(payload.get("falhas_anexos") or [])
    n_falhas = int(payload.get("n_falhas_anexos") or 0)
    # continuacao enfileirada por uma versao anterior (sem a chave): trata as
    # falhas como passageiras — a unidade e refeita, nada se perde
    n_pendentes = int(payload.get("n_pendentes_anexos", n_falhas) or 0)
    if spec.iter_docs and not payload.get("anexos_feitos"):
        try:
            n_ok, n_falhas, falhas, n_pendentes = _baixa_anexos(
                spec, dataset, recorte, siglas, job_id, documento_id)
        except _Cancelado:
            log.info("Job %s cancelado durante os documentos de %s %s", job_id, dataset, rotulo)
            return
        except SoftTimeLimitExceeded:
            _continua_depois(payload, job_id, documento_id, "os documentos")
            return
        log.info("%s %s: %d documentos baixados, %d falha(s)", dataset, rotulo, n_ok, n_falhas)
        if time.monotonic() - inicio > config.TAREFA_LIMITE_BRANDO_S / 2:
            # os anexos levaram muito tempo: o CSV vai para uma tarefa nova, com o
            # tempo inteiro (senao estouraria o limite no meio)
            _continua_depois(dict(payload, anexos_feitos=True, falhas_anexos=falhas, n_falhas_anexos=n_falhas,
                                  n_pendentes_anexos=n_pendentes),
                             job_id, documento_id, "o CSV")
            return
    erro_anexos = (
        f"{n_falhas} documento(s) anexo(s) não baixado(s): " + "; ".join(falhas[:3])
        if n_falhas else None
    )
    # planilha gravada + anexos faltando: a unidade e SUCCESS (entra no .zip, no
    # aviso e na cobertura) com o motivo em 'erro'; se alguma falha e passageira,
    # anexos_pendentes faz a proxima coleta refaze-la. Antes ficava FAILED — e,
    # com falha definitiva (acesso negado, arquivo grande), FAILED para sempre.
    anexos_pendentes = (n_pendentes > 0) if n_falhas else None

    def _mark(status: DownloadStatus, erro=None):
        with SessionLocal() as s:
            _fecha_documento(s, documento_id, job_id, status_download=status, erro=erro)

    with tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES) as tmp:
        try:
            total_rows, _ = _linhas_para_csv(spec.iter_rows(recorte, siglas), tmp, job_id, documento_id)
        except _Cancelado:
            log.info("Job %s cancelado durante a coleta de %s %s", job_id, dataset, rotulo)
            return
        except SoftTimeLimitExceeded:
            log.error("%s %s: passou do tempo limite montando o CSV", dataset, rotulo)
            _mark(DownloadStatus.FAILED,
                  f"Passou do tempo limite da tarefa ({config.TAREFA_LIMITE_BRANDO_S // 60} min) montando a "
                  "planilha — colete o período em partes menores")
            return

        if total_rows == 0:
            if n_pendentes:
                _mark(DownloadStatus.FAILED, erro_anexos)  # sem planilha: falha visivel, refeita
                return
            if erro_anexos:
                with SessionLocal() as s:
                    _fecha_documento(s, documento_id, job_id, status_download=DownloadStatus.SEM_DADOS,
                                     erro=erro_anexos)
                return
            # nao e erro: o orgao simplesmente nao publicou nada no periodo
            _mark(DownloadStatus.SEM_DADOS)
            log.info("%s %s sem dados publicados", dataset, rotulo)
            return

        digest, size = _sha_e_tamanho(tmp)

        slug = transparencia.orgao_slug(orgao) if orgao else None
        label = slug or "todos"
        if orgao:
            # pasta por sigla canonica, igual ao crawl: downloads/SESPA/<dataset>/...
            base = f"{slug}/{dataset}/{rotulo}"
        else:
            base = f"{dataset}/{rotulo}"
        path = (
            f"{config.MINIO_BUCKET}/{base}/"
            f"{dataset}-{rotulo}-{label}.csv"
        )
        fechar = dict(
            minio_path=path, tamanho_bytes=size,
            status_download=DownloadStatus.SUCCESS,
            downloaded_at=datetime.now(timezone.utc),
            erro=erro_anexos, anexos_pendentes=anexos_pendentes,
        )
        if hash_anterior == digest and caminho_anterior == path:
            # re-coleta (force) com conteudo igual: o arquivo ja esta la
            with SessionLocal() as s:
                _fecha_documento(s, documento_id, job_id, hash_sha256=digest, **fechar)
            log.info("%s %s sem mudancas desde a ultima coleta", dataset, rotulo)
            return

        # Cada unidade (dataset x periodo x orgao) tem o PROPRIO arquivo: mesmo
        # com conteudo identico ao de outra unidade, grava na pasta dela (antes
        # so apontava pro arquivo alheio e a pasta do orgao ficava vazia).
        _publica_arquivo(tmp, path, size, "text/csv")

        with SessionLocal() as s:
            dono = s.execute(
                select(Documento.id).where(
                    Documento.hash_sha256 == digest, Documento.id != documento_id
                )
            ).scalar_one_or_none()
            try:
                # hash e UNIQUE global: se outra unidade ja e dona, fica sem hash
                _fecha_documento(
                    s, documento_id, job_id,
                    hash_sha256=None if dono else digest, **fechar,
                )
            except IntegrityError:
                s.rollback()  # outra unidade gravou o mesmo hash agora ha pouco
                _fecha_documento(s, documento_id, job_id, hash_sha256=None, **fechar)
        log.info(
            "%s %s ok: %d registros (%d bytes) -> %s",
            dataset, rotulo, total_rows, size, path,
        )

    time.sleep(config.DOWNLOAD_DELAY_SECONDS)


# ---------- fontes genericas (coleta configurada pelo painel) ----------


def start_coleta_job(session, secretaria) -> ScrapingJob:
    """Cria o job de uma fonte 'coleta' e enfileira a coleta."""
    job = ScrapingJob(secretaria_id=secretaria.id, status=JobStatus.RUNNING, tipo="coleta")
    session.add(job)
    session.flush()
    session.add(JobPending(job_id=job.id, pending=1))
    session.commit()
    try:
        coletar_fonte.apply_async(
            args=[{"job_id": str(job.id), "secretaria_id": str(secretaria.id)}]
        )
    except Exception:
        log.exception("Falha ao enfileirar coletar_fonte do job %s", job.id)
        session.execute(
            update(ScrapingJob)
            .where(ScrapingJob.id == job.id)
            .values(status=JobStatus.FAILED, completed_at=datetime.now(timezone.utc))
        )
        session.commit()
        raise
    return job


def _coleta_de_arquivos(job_id: uuid.UUID, secretaria_id: uuid.UUID, sigla: str, cfg,
                        unidade: str | None = None) -> None:
    """Modo 'arquivos' de uma fonte de coleta: le a lista (JSON, paginada) e poe cada
    arquivo citado (Drive / planilha do Google / arquivo do proprio portal) na fila de
    download, como se um robo de PDFs o tivesse achado. Nao gera CSV."""
    if _ja_feita(job_id, unidade):
        return  # reentrega: a lista ja foi lida e gravada
    avisos: list[str] = []
    try:
        urls = coleta.urls_de_arquivos(
            coleta.buscar_linhas(cfg, pausa=config.DISCOVERY_DELAY_SECONDS, avisos=avisos), cfg.url
        )
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if 400 <= code < 500 and code not in (408, 429):
            log.warning("Coleta %s: HTTP %d em %s", sigla, code, exc.request.url)
            _falha_da_lista(job_id, unidade, f"o site respondeu HTTP {code}")
            return
        raise
    except ValueError as exc:  # caminho inexistente (JSONDecodeError sobe p/ retry)
        if isinstance(exc, json.JSONDecodeError):
            raise
        log.warning("Coleta %s: %s", sigla, exc)
        _falha_da_lista(job_id, unidade, str(exc))
        return
    except SoftTimeLimitExceeded:
        _falha_da_lista(job_id, unidade, "a leitura da lista passou do tempo limite da tarefa — "
                                         "reduza o máximo de páginas")
        return

    filhos, ja = [], 0
    with SessionLocal() as s:
        if not _trava_job_ativo(s, job_id):
            log.info("Job %s nao esta mais em andamento — lista de %s descartada", job_id, sigla)
            return
        for u in dict.fromkeys(normalize_url(x) for x in urls):
            doc_id = s.execute(
                pg_insert(Documento)
                .values(secretaria_id=secretaria_id, job_id=job_id, url_origem=u,
                        status_download=DownloadStatus.PENDING)
                .on_conflict_do_nothing(index_elements=["url_origem"])
                .returning(Documento.id)
            ).scalar_one_or_none()
            if doc_id is None:
                if _de_outra_tarefa(s, u, job_id):
                    ja += 1
                continue  # ja temos (ou ja esta na fila): nao baixa de novo
            _inc_pending(s, job_id)
            filhos.append(_filho("download_document", _id_tarefa(job_id, "doc", doc_id),
                                 _payload_download(u, job_id, secretaria_id, doc_id), doc_id))
        extra = {"progresso_json": json.dumps({"aviso": " · ".join(avisos)}, ensure_ascii=False)} if avisos else {}
        s.execute(
            update(ScrapingJob).where(ScrapingJob.id == job_id)
            .values(total_pdfs_encontrados=len(filhos), ja_existiam=ja, **extra)
        )
        finish_task_unit(s, job_id, unidade, filhos)  # a propria leitura da lista terminou
    _publica_filhos(job_id, unidade, filhos)
    log.info("Coleta %s: %d arquivos na lista, %d novos", sigla, len(urls), len(filhos))


def _coleta_de_arquivo(job_id: uuid.UUID, secretaria_id: uuid.UUID, sigla: str, cfg,
                       unidade: str | None = None) -> None:
    """Modo 'arquivo' de uma fonte de coleta: cada endereco (um por combinacao
    das variaveis) entra na fila de download e e guardado como veio. Um
    endereco ja baixado por esta fonte volta para a fila — o download confere
    tamanho e data no site e so baixa de novo se o arquivo mudou."""
    if _ja_feita(job_id, unidade):
        return  # reentrega: os enderecos ja foram postos na fila
    urls = list(dict.fromkeys(normalize_url(u) for u in coleta.enderecos(cfg)))
    filhos, ja = [], 0
    with SessionLocal() as s:
        if not _trava_job_ativo(s, job_id):
            log.info("Job %s nao esta mais em andamento — arquivos de %s descartados", job_id, sigla)
            return
        for u in urls:
            doc_id = s.execute(
                pg_insert(Documento)
                .values(secretaria_id=secretaria_id, job_id=job_id, url_origem=u,
                        status_download=DownloadStatus.PENDING)
                .on_conflict_do_nothing(index_elements=["url_origem"])
                .returning(Documento.id)
            ).scalar_one_or_none()
            if doc_id is None:
                # created_at = agora: senao o reconciliador ve o doc re-enfileirado
                # como orfao antigo e o encerra no meio da fila
                doc_id = s.execute(
                    update(Documento)
                    .where(Documento.url_origem == u, Documento.secretaria_id == secretaria_id,
                           Documento.job_id.is_distinct_from(job_id),
                           Documento.status_download != DownloadStatus.PENDING)
                    .values(job_id=job_id, status_download=DownloadStatus.PENDING, created_at=func.now())
                    .returning(Documento.id)
                ).scalar_one_or_none()
            if doc_id is None:
                if _de_outra_tarefa(s, u, job_id):
                    ja += 1  # de outra fonte, ou ainda na fila de outra tarefa
                continue
            _inc_pending(s, job_id)
            filhos.append(_filho("download_document", _id_tarefa(job_id, "doc", doc_id),
                                 _payload_download(u, job_id, secretaria_id, doc_id), doc_id))
        s.execute(
            update(ScrapingJob).where(ScrapingJob.id == job_id)
            .values(total_pdfs_encontrados=len(filhos), ja_existiam=ja)
        )
        finish_task_unit(s, job_id, unidade, filhos)
    _publica_filhos(job_id, unidade, filhos)
    log.info("Coleta %s: %d endereco(s) de arquivo, %d na fila", sigla, len(urls), len(filhos))


def _falha_da_lista(job_id, unidade, motivo: str) -> None:
    """A lista de arquivos nao pode ser lida: fecha a unidade e, sem nenhum
    arquivo no job, o job fica como falha com o motivo (antes: 'concluido')."""
    with SessionLocal() as s:
        finish_task_unit(s, job_id, unidade)
    _falha_da_raiz(job_id, motivo)


@celery.task(
    base=DeadLetterTask,
    bind=True,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=config.RETRY_BASE_SECONDS,
    retry_backoff_max=3600,
    retry_jitter=True,
    max_retries=config.MAX_RETRIES,
)
def coletar_fonte(self, payload: dict):
    """Executa a coleta de uma fonte generica: busca JSON/tabela (com paginacao),
    junta tudo num CSV unico e grava em MinIO + downloads/<sigla>/<ano>/."""
    job_id = uuid.UUID(payload["job_id"])
    secretaria_id = uuid.UUID(payload["secretaria_id"])
    if _job_cancelado(job_id):
        log.info("Job %s cancelado — coleta descartada", job_id)
        return

    with SessionLocal() as s:
        sec = s.get(Secretaria, secretaria_id)
        if sec is None or not sec.coleta:
            log.error("Fonte %s sem configuracao de coleta", secretaria_id)
            finish_task_unit(s, job_id, self.request.id)
            return
        sigla = sec.sigla
        try:
            cfg = coleta.ColetaConfig(**sec.coleta)
        except ValueError as exc:
            # configuracao que deixou de valer (ex.: limite de combinacoes
            # diminuido): falha com o motivo, em vez de ir para a fila de erros
            log.warning("Coleta %s: configuracao invalida: %s", sigla, exc)
            finish_task_unit(s, job_id, self.request.id)
            _falha_da_raiz(job_id, "A configuração da fonte não é mais válida — abra a fonte, "
                                   "use \"Testar\" e salve de novo")
            return
        s.execute(
            update(ScrapingJob).where(ScrapingJob.id == job_id).values(total_pdfs_encontrados=1)
        )
        s.commit()
    _batimento(job_id, intervalo_s=0)

    if cfg.modo == "arquivos":
        return _coleta_de_arquivos(job_id, secretaria_id, sigla, cfg, self.request.id)
    if cfg.modo == "arquivo":
        return _coleta_de_arquivo(job_id, secretaria_id, sigla, cfg, self.request.id)

    agora = datetime.now(timezone.utc)
    url_origem = f"coleta://{sigla}/{job_id}"

    def _registra(s, **values):
        """Cria o documento do resultado e desconta a pendencia — so se o insert
        aconteceu (reentrega da task nao desconta duas vezes)."""
        novo = s.execute(
            pg_insert(Documento)
            .values(secretaria_id=secretaria_id, job_id=job_id, url_origem=url_origem, **values)
            .on_conflict_do_nothing(index_elements=["url_origem"])
            .returning(Documento.id)
        ).scalar_one_or_none()
        if novo is not None:
            finish_task_unit(s, job_id)
        else:
            s.commit()

    def _falha(motivo: str):
        log.warning("Coleta %s falhou: %s", sigla, motivo)
        with SessionLocal() as s:
            _registra(s, status_download=DownloadStatus.FAILED, erro=motivo[:500])
        _falha_da_raiz(job_id, motivo[:500])  # o job aparece como falha, com o motivo

    avisos: list[str] = []

    def _guarda_aviso(s):
        """Aviso de que a coleta parou no limite de paginas (o site pode ter
        mais): fica no job para o painel mostrar junto do resultado."""
        if avisos:
            s.execute(update(ScrapingJob).where(ScrapingJob.id == job_id)
                      .values(progresso_json=json.dumps({"aviso": " · ".join(avisos)}, ensure_ascii=False)))

    with tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES) as tmp:
        try:
            total, n_colunas = _linhas_para_csv(
                coleta.buscar_linhas(cfg, pausa=config.DISCOVERY_DELAY_SECONDS, avisos=avisos), tmp, job_id
            )
        except _Cancelado:
            log.info("Job %s cancelado durante a coleta", job_id)
            return
        except SoftTimeLimitExceeded:
            return _falha(f"A coleta passou do tempo limite da tarefa ({config.TAREFA_LIMITE_BRANDO_S // 60} min) "
                          "— reduza o máximo de páginas da fonte")
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if 400 <= code < 500 and code not in (408, 429):
                return _falha(f"HTTP {code} em {exc.request.url}")
            raise
        except ValueError as exc:  # caminho/tabela inexistente (JSONDecodeError sobe p/ retry)
            if isinstance(exc, json.JSONDecodeError):
                raise
            return _falha(str(exc))
        if total == 0:
            log.info("Coleta %s: o site respondeu sem nenhum registro", sigla)
            with SessionLocal() as s:
                _registra(s, status_download=DownloadStatus.SEM_DADOS)
            return

        digest, size = _sha_e_tamanho(tmp)

        with SessionLocal() as s:
            dupe = s.execute(
                select(Documento).where(Documento.hash_sha256 == digest)
            ).scalar_one_or_none()
            if dupe and dupe.secretaria_id == secretaria_id:
                _guarda_aviso(s)
                _registra(
                    s, minio_path=dupe.minio_path, tamanho_bytes=size,
                    status_download=DownloadStatus.SUCCESS, downloaded_at=agora,
                )
                log.info("Coleta %s identica a %s — nada novo", sigla, dupe.minio_path)
                return

        nome = f"{sigla.lower()}-{agora:%Y-%m-%d_%H%M%S}.csv"
        path = f"{config.MINIO_BUCKET}/{sigla.lower()}/{agora:%Y}/{nome}"
        _publica_arquivo(tmp, path, size, "text/csv")

        fechar = dict(
            minio_path=path, tamanho_bytes=size, magic_byte_valido=True,
            status_download=DownloadStatus.SUCCESS, downloaded_at=agora,
        )
        with SessionLocal() as s:
            try:
                # dupe de OUTRA fonte: copia propria nesta pasta, sem o hash (UNIQUE)
                _guarda_aviso(s)
                _registra(s, hash_sha256=None if dupe else digest, **fechar)
            except IntegrityError:
                s.rollback()
                _guarda_aviso(s)
                _registra(s, hash_sha256=None, **fechar)
        log.info("Coleta %s ok: %d registros, %d colunas -> %s", sigla, total, n_colunas, path)


def _job_encerrado(job_id) -> bool:
    """True se a coleta (job) ja terminou/foi cancelada. Desconhecido = False (mantem)."""
    try:
        jid = uuid.UUID(str(job_id))
    except (ValueError, TypeError):
        return False
    with SessionLocal() as s:
        st = s.execute(select(ScrapingJob.status).where(ScrapingJob.id == jid)).scalar_one_or_none()
    return st is not None and st != JobStatus.RUNNING


def _reenvia_morta(task_name: str, payload: dict) -> None:
    """Republica uma tarefa da fila de erros numa tarefa NOVA. Unidade sem
    documento (pagina, enumeracao) de um job em andamento volta a contar no
    job: a morte dela ja tinha sido descontada, e a tarefa nova desconta de
    novo ao terminar (antes o job concluia com a pagina ainda rodando)."""
    tid = str(uuid.uuid4())
    jid = None
    if payload.get("job_id") and not payload.get("documento_id"):
        try:
            jid = _uuid(payload["job_id"])
        except (ValueError, TypeError, AttributeError):
            jid = None
    if jid is not None:
        with SessionLocal() as s:
            _inc_pending(s, jid)
            s.commit()
    try:
        celery.send_task(task_name, args=[payload], task_id=tid)
    except Exception:
        if jid is not None:
            with SessionLocal() as s:
                finish_task_unit(s, jid, tid)
        raise


def requeue_dead_letters(limit: int = 100, pular_documentos: bool = False) -> int:
    """Consome a q.dead e republica na fila original (novo ciclo de retries).

    Dead letters so contem o formato {'task', 'payload'} gravado pelo
    DeadLetterTask; payloads de tasks desconhecidas sao descartados."""
    try:
        conn = broker._connect()
    except pika.exceptions.AMQPError:
        log.exception("RabbitMQ indisponivel para requeue")
        return 0
    requeued = 0
    descartadas = 0
    encerrados: dict = {}
    try:
        ch = conn.channel()
        for _ in range(limit):
            method, _props, body = ch.basic_get(queue=config.Q_DEAD, auto_ack=False)
            if method is None:
                break
            try:
                msg = json.loads(body)
                if not isinstance(msg, dict):
                    # lista/texto solto: antes quebrava aqui, voltava para o inicio da
                    # fila e travava o reprocessamento de todas as outras para sempre
                    ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
                    log.warning("Dead letter descartada (formato desconhecido): %.200r", body)
                    continue
                # Formato gravado por send_to_dead: {"payload": {"task": nome,
                # "payload": {...}}, "reason": "..."}
                inner = msg.get("payload")
                if not isinstance(inner, dict) or "task" not in inner:
                    inner = msg
                task_name, payload = inner.get("task"), inner.get("payload")
                if pular_documentos and isinstance(payload, dict) and payload.get("documento_id"):
                    # o documento ja esta FAILED: refazer_falhas o recoloca numa tarefa nova
                    ch.basic_ack(delivery_tag=method.delivery_tag)
                    continue
                jid = payload.get("job_id") if isinstance(payload, dict) else None
                if jid and not payload.get("documento_id"):  # tarefa de pagina (nao de arquivo)
                    if jid not in encerrados:
                        encerrados[jid] = _job_encerrado(jid)
                    if encerrados[jid]:
                        # pagina de uma coleta que ja acabou: devolver so enche a fila de descoberta
                        ch.basic_ack(delivery_tag=method.delivery_tag)
                        descartadas += 1
                        continue
                if task_name in DEAD_REQUEUEABLE and isinstance(payload, dict):
                    _reenvia_morta(task_name, payload)
                    ch.basic_ack(delivery_tag=method.delivery_tag)
                    requeued += 1
                else:
                    ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
                    log.warning("Dead letter descartada (task desconhecida): %r", task_name)
            except json.JSONDecodeError:
                ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
                log.warning("Dead letter descartada (payload invalido)")
            except Exception:
                log.exception("Falha ao reprocessar dead letter — devolvendo a fila")
                ch.basic_nack(delivery_tag=method.delivery_tag, requeue=True)
                break
    finally:
        conn.close()
    if descartadas:
        log.info("Dead letters de coletas ja encerradas descartadas: %d", descartadas)
    return requeued


# ---------- falhas: refazer e descartar pelo painel ----------


def _filtro_permanentes():
    """Documentos cujo motivo NAO e permanente (vale tentar de novo)."""
    return and_(
        or_(Documento.erro.is_(None), and_(*[~Documento.erro.startswith(p) for p in ERROS_PERMANENTES])),
        Documento.anexos_pendentes.is_not(False),  # anexos que o site recusa (403, grande demais)
    )


def so_anexos_faltando():
    """Unidade com a planilha gravada (SUCCESS) e anexos que nao vieram: entra na
    lista de falhas — refazer refaz a unidade; descartar so tira a anotacao (a
    planilha continua no .zip, no aviso e na cobertura)."""
    return and_(Documento.status_download == DownloadStatus.SUCCESS, Documento.anexos_pendentes.is_not(None))


def falha_permanente(erro, anexos_pendentes=None) -> bool:
    return bool(erro and erro.startswith(ERROS_PERMANENTES)) or anexos_pendentes is False


def fonte_do_documento(url: str, sigla: str) -> str:
    """Chave da 'fonte' de uma falha: o dataset (dados abertos) ou a sigla do portal."""
    if url.startswith("transparencia://"):
        return url.split("://", 1)[1].split("/", 1)[0]
    return sigla


def recorte_de_url(url: str):
    """'transparencia://folha/2025/03/SESPA' -> ('folha', {'ano': 2025, 'mes': 3}, 'SESPA').
    None se a chave nao for reconhecida (formato antigo, dataset removido...)."""
    if "?" in url or not url.startswith("transparencia://"):
        return None
    dataset, _, cauda = url.split("://", 1)[1].partition("/")
    if dataset not in transparencia.DATASETS or not cauda:
        return None
    partes = cauda.split("/")
    p0 = partes[0]
    if p0 == "snapshot":
        recorte, resto = {}, partes[1:]
    elif re.fullmatch(r"\d{4}-\d{2}_\d{4}-\d{2}", p0):
        a, b = p0.split("_")
        recorte = {"ano_ini": int(a[:4]), "mes_ini": int(a[5:]), "ano_fim": int(b[:4]), "mes_fim": int(b[5:])}
        resto = partes[1:]
    elif re.fullmatch(r"\d{4}", p0):
        if len(partes) > 1 and re.fullmatch(r"\d{2}", partes[1]):
            recorte, resto = {"ano": int(p0), "mes": int(partes[1])}, partes[2:]
        else:
            recorte, resto = {"ano": int(p0)}, partes[1:]
    else:
        return None
    return dataset, recorte, ("/".join(resto) or None)


def _tarefa_para(doc: Documento):
    """(nome da task, payload sem job_id) para refazer o documento, ou None."""
    url = doc.url_origem
    if url.startswith(("http://", "https://")):
        return "app.tasks.download_document", {
            "url": url, "secretaria_id": str(doc.secretaria_id), "documento_id": str(doc.id),
        }
    alvo = recorte_de_url(url)
    if alvo:
        dataset, recorte, orgao = alvo
        return "app.tasks.fetch_dataset_mes", {
            "documento_id": str(doc.id), "dataset": dataset, "recorte": recorte, "orgao": orgao,
        }
    return None


def _falhas_selecionadas(session, fonte, motivo, incluir_permanentes):
    q = (
        select(Documento, Secretaria.sigla)
        .join(Secretaria, Secretaria.id == Documento.secretaria_id)
        .where(or_(Documento.status_download == DownloadStatus.FAILED, so_anexos_faltando()))
    )
    if motivo == "":  # falhas antigas, sem motivo gravado
        q = q.where(Documento.erro.is_(None))
    elif motivo:
        q = q.where(Documento.erro.startswith(motivo))
    elif not incluir_permanentes:
        q = q.where(_filtro_permanentes())
    rows = session.execute(q).all()
    return [(d, sg) for d, sg in rows if not fonte or fonte_do_documento(d.url_origem, sg) == fonte]


def refazer_falhas(session, fonte=None, motivo=None, incluir_permanentes=False):
    """Recoloca falhas numa tarefa NOVA e visivel no painel ('Nova tentativa das
    falhas', com progresso). Sem filtros: tudo que vale tentar (links quebrados e
    nao-PDF ficam de fora). Devolve (job ou None, quantos refeitos, quantos sem como refazer)."""
    itens, sem_como = [], 0
    for doc, _sg in _falhas_selecionadas(session, fonte, motivo, incluir_permanentes):
        t = _tarefa_para(doc)
        if t:
            itens.append((doc, t))
        else:
            sem_como += 1
    if not itens:
        return None, 0, sem_como
    sec = get_or_create_transparencia(session)
    job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING, tipo="refazer",
                      total_pdfs_encontrados=len(itens))
    session.add(job)
    session.flush()
    session.add(JobPending(job_id=job.id, pending=len(itens)))
    agora = datetime.now(timezone.utc)
    for doc, (_task, payload) in itens:
        payload["job_id"] = str(job.id)
        doc.status_download, doc.job_id, doc.created_at, doc.erro = DownloadStatus.PENDING, job.id, agora, None
    session.commit()
    for doc, (task, payload) in itens:
        try:
            celery.send_task(task, args=[payload])
        except Exception:
            log.exception("Refazer: falha ao enfileirar %s", doc.url_origem)
            _fecha_documento(session, doc.id, job.id, status_download=DownloadStatus.FAILED,
                             erro="Não consegui pôr na fila de download")
    return job, len(itens), sem_como


def descartar_falhas(session, fonte=None, motivo=None, so_permanentes=False) -> int:
    """Tira falhas da lista: viram DESCARTADO (nao contam e nao sao refeitas). O
    registro fica, para o crawl nao baixar o mesmo link quebrado todo dia."""
    selecionadas = _falhas_selecionadas(session, fonte, motivo, incluir_permanentes=True)
    if so_permanentes:
        selecionadas = [(d, s) for d, s in selecionadas if falha_permanente(d.erro, d.anexos_pendentes)]
    for doc, _s in selecionadas:
        if doc.status_download == DownloadStatus.SUCCESS:  # so a anotacao dos anexos: a planilha fica
            doc.erro, doc.anexos_pendentes = None, None
        else:
            doc.status_download = DownloadStatus.DESCARTADO
    session.commit()
    return len(selecionadas)


def descartar_paginas_fila_erros(limit: int = 100000) -> int:
    """Tira da fila de erros as PAGINAS de portal que esgotaram as tentativas (sites
    que nao respondem). Mensagens de documento ficam (sao tratadas por refazer_falhas)."""
    try:
        conn = broker._connect()
    except (pika.exceptions.AMQPError, OSError):
        log.exception("RabbitMQ indisponivel para limpar a fila de erros")
        return 0
    descartadas, manter = 0, []
    try:
        ch = conn.channel()
        for _ in range(limit):
            method, _props, body = ch.basic_get(queue=config.Q_DEAD, auto_ack=False)
            if method is None:
                break
            try:
                msg = json.loads(body)
                inner = msg.get("payload") if isinstance(msg, dict) else None
                payload = inner.get("payload") if isinstance(inner, dict) else None
            except (json.JSONDecodeError, AttributeError):
                payload = None
            if isinstance(payload, dict) and payload.get("documento_id"):
                manter.append(method.delivery_tag)
            else:
                ch.basic_ack(delivery_tag=method.delivery_tag)
                descartadas += 1
        for tag in manter:
            ch.basic_nack(delivery_tag=tag, requeue=True)
    finally:
        conn.close()
    return descartadas


# ---------- envio ao Google Drive (rclone) ----------

_ID_PASTA = r"[A-Za-z0-9_-]{10,}"


def pasta_drive_do_link(link: str) -> str | None:
    """ID da pasta a partir do link do Drive (ou do proprio ID colado)."""
    s = (link or "").strip()
    m = re.search(rf"/folders/({_ID_PASTA})", s) or re.search(rf"[?&]id=({_ID_PASTA})", s)
    if m:
        return m.group(1)
    return s if re.fullmatch(_ID_PASTA, s) else None


def drive_conectado() -> bool:
    segredos.migra(config.RCLONE_CONFIG_ANTIGO, config.RCLONE_CONFIG)
    try:
        with open(config.RCLONE_CONFIG, encoding="utf-8") as f:
            return "[gdrive]" in f.read()
    except OSError:
        return False


def salvar_conexao_drive(token: str) -> None:
    """Grava a autorizacao da conta Google (o codigo do 'rclone authorize drive')
    na pasta de segredos — nunca dentro da pasta de arquivos."""
    t = (token or "").strip()
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j < i:
        raise ValueError("Código inválido: cole o texto que começa com {\"access_token\"")
    dados = json.loads(t[i:j + 1])
    if not isinstance(dados, dict) or not dados.get("refresh_token"):
        raise ValueError("Código incompleto: falta o refresh_token (copie o texto inteiro)")
    conteudo = f"[gdrive]\ntype = drive\nscope = drive\ntoken = {json.dumps(dados, separators=(',', ':'))}\n"
    segredos.grava(config.RCLONE_CONFIG, conteudo)
    segredos.apaga(config.RCLONE_CONFIG_ANTIGO)  # uma autorizacao antiga nao volta pela migracao


def desconectar_drive() -> None:
    segredos.apaga(config.RCLONE_CONFIG, config.RCLONE_CONFIG_ANTIGO)


def _grava_progresso(job_id, **dados) -> None:
    with SessionLocal() as s:
        s.execute(update(ScrapingJob).where(ScrapingJob.id == job_id)
                  .values(progresso_json=json.dumps(dados, ensure_ascii=False)))
        # atividade: um envio longo (dias) nao e tratado como parado
        s.execute(update(JobPending).where(JobPending.job_id == job_id).values(atividade_em=func.now()))
        s.commit()


def start_envio_drive(session, pasta_id: str, subpasta: str = "") -> ScrapingJob:
    sec = get_or_create_transparencia(session)
    job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING, tipo="drive",
                      progresso_json=json.dumps({"fase": "preparando", "subpasta": subpasta}))
    session.add(job)
    session.flush()
    session.add(JobPending(job_id=job.id, pending=1))
    session.commit()
    enviar_drive.apply_async(args=[{"job_id": str(job.id), "pasta_id": pasta_id, "subpasta": subpasta}])
    return job


DRIVE_LIMITE_S = 7 * 24 * 3600  # um envio inicial grande leva dias


# acks_late=False: a mensagem e confirmada ao comecar. Um envio de dias passava
# do consumer_timeout do RabbitMQ, a mensagem voltava a fila e o envio
# recomecava para sempre. Se o worker cair no meio, o reconciliador marca a
# tarefa como falha (sem atividade) e basta mandar de novo (so envia o que falta).
@celery.task(bind=True, acks_late=False, soft_time_limit=DRIVE_LIMITE_S, time_limit=DRIVE_LIMITE_S + 120)
def enviar_drive(self, payload: dict):
    """Copia a pasta de arquivos (ou uma subpasta) para a pasta do Drive. So envia
    o que ainda nao esta la; andamento lido das estatisticas do rclone."""
    import subprocess

    job_id = uuid.UUID(payload["job_id"])
    if _job_cancelado(job_id):
        return
    try:
        # de novo aqui (a rota ja valida): a mensagem pode vir de um requeue ou
        # de fora do painel, e pasta oculta (segredos antigos) nunca vai ao Drive
        sub = storage.subpasta_visivel(payload.get("subpasta"))
    except ValueError as exc:
        _encerra_drive(job_id, False, {"fase": "falhou", "subpasta": str(payload.get("subpasta"))[:200],
                                       "erro": str(exc)})
        return
    segredos.migra(config.RCLONE_CONFIG_ANTIGO, config.RCLONE_CONFIG)
    origem = storage.caminho(sub) if sub else storage.raiz()
    cmd = [
        config.RCLONE_BIN, "copy", str(origem), f"gdrive:{sub}" if sub else "gdrive:",
        "--config", config.RCLONE_CONFIG, "--drive-root-folder-id", payload["pasta_id"],
        "--exclude", ".*", "--exclude", ".*/**", "--exclude", "_manutencao/**",
        "--transfers", "8", "--checkers", "16", "--retries", "5",
        "--use-json-log", "--log-level", "NOTICE", "--stats", "15s", "--stats-log-level", "NOTICE",
    ]
    prog = {"fase": "verificando", "subpasta": sub, "feitos": 0, "total": 0,
            "verificados": 0, "bytes": 0, "total_bytes": 0, "erros": 0}
    _grava_progresso(job_id, **prog)
    ultimo_erro, cancelado = None, False
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        _encerra_drive(job_id, False, {**prog, "fase": "falhou", "erro": f"rclone não encontrado: {exc}"})
        return
    try:
        for linha in proc.stderr:
            try:
                ev = json.loads(linha)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            st = ev.get("stats")
            if isinstance(st, dict):
                prog.update(
                    fase="enviando" if st.get("totalTransfers") else "verificando",
                    feitos=st.get("transfers", 0), total=st.get("totalTransfers", 0),
                    verificados=st.get("checks", 0), bytes=st.get("bytes", 0),
                    total_bytes=st.get("totalBytes", 0), erros=st.get("errors", 0),
                )
                _grava_progresso(job_id, **prog)
                if _job_cancelado(job_id):
                    cancelado = True
                    proc.terminate()
            elif ev.get("level") in ("error", "critical"):
                ultimo_erro = str(ev.get("msg", ""))[:300]
    except SoftTimeLimitExceeded:
        proc.terminate()
        proc.wait()
        _encerra_drive(job_id, False, {**prog, "fase": "falhou",
                                       "erro": "O envio passou do limite de 7 dias — mande de novo para continuar "
                                               "(só envia o que falta)"})
        return
    rc = proc.wait()
    if cancelado:
        return
    ok = rc == 0
    if not ok:
        prog["erro"] = ultimo_erro or f"o rclone terminou com código {rc}"
        if "invalid_grant" in (ultimo_erro or "") or "token" in (ultimo_erro or "").lower():
            prog["erro"] = "A autorização do Google expirou ou foi revogada: conecte a conta de novo."
    _encerra_drive(job_id, ok, {**prog, "fase": "concluido" if ok else "falhou"})


def _encerra_drive(job_id, ok: bool, prog: dict) -> None:
    _grava_progresso(job_id, **prog)
    with SessionLocal() as s:
        if ok:
            finish_task_unit(s, job_id, "drive")  # unidade unica do job: nao desconta duas vezes
        else:
            s.execute(update(ScrapingJob).where(ScrapingJob.id == job_id, ScrapingJob.status == JobStatus.RUNNING)
                      .values(status=JobStatus.FAILED, completed_at=datetime.now(timezone.utc)))
            s.execute(update(JobPending).where(JobPending.job_id == job_id).values(pending=0))
            s.commit()
