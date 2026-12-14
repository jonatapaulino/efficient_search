import io
import json
import logging
import os
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi_pagination import Page
from fastapi_pagination.ext.sqlalchemy import paginate
from pydantic import BaseModel
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app import auto_dados, coleta, config, notificacoes, storage, transparencia
from app.database import SessionLocal
from app.models import (
    ColetaFila, CrawledPage, Documento, DownloadStatus, JobPending, JobStatus, ScrapingJob, Secretaria,
    UnidadeFeita,
)
from app.schemas import (
    DocumentoOut,
    FolhaOpcoesOut,
    FolhaStartRequest,
    JobListOut,
    JobStartRequest,
    JobStartResponse,
    JobStatusOut,
    OverviewOut,
    ColetaIn,
    SecretariaIn,
    SecretariaOut,
    SecretariaUpdate,
)
from app.tasks import (
    avancar_fila, celula_segura, descartar_falhas, descartar_paginas_fila_erros,
    desconectar_drive, drive_conectado, pasta_drive_do_link, salvar_conexao_drive, start_envio_drive,
    falha_permanente, fonte_do_documento, marcar_como_avisados, refazer_falhas, so_anexos_faltando,
    requeue_dead_letters, start_coleta_job, start_dataset_job, start_job_for_secretaria,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")


def get_session():
    with SessionLocal() as s:
        yield s


_CACHE_CURTO: dict = {}


def _cache_curto(chave, ttl: float, fn):
    """Reaproveita o resultado por `ttl` segundos. O painel consulta a cada 5s
    (e cada aba aberta multiplica): sem isso cada consulta abria uma conexao
    nova no RabbitMQ e listava todos os PDFs do Diario no MinIO."""
    agora = time.monotonic()
    hit = _CACHE_CURTO.get(chave)
    if hit and agora - hit[0] < ttl:
        return hit[1]
    valor = fn()
    _CACHE_CURTO[chave] = (agora, valor)
    return valor


# fontes "virtuais" da tela inicial que disparam um dataset (nao um crawl)
_FONTES_DATASET = {"IOEPA": "diario_oficial"}


@router.post("/jobs/start", response_model=JobStartResponse, status_code=status.HTTP_202_ACCEPTED)
def start_jobs(req: JobStartRequest, s: Session = Depends(get_session)):
    # Valida todas as siglas antes de disparar qualquer job — evita
    # disparo parcial quando uma sigla no meio da lista e invalida.
    secs = []
    for sigla in req.secretarias:
        sec = s.execute(
            select(Secretaria).where(Secretaria.sigla == sigla.upper())
        ).scalar_one_or_none()
        if sec is None:
            raise HTTPException(404, f"Secretaria '{sigla}' nao cadastrada")
        if not sec.is_ativa:
            raise HTTPException(400, f"Secretaria '{sigla}' esta inativa")
        if sec.sigla not in _FONTES_DATASET and sec.tipo not in ("crawl", "coleta"):
            raise HTTPException(
                400,
                f"'{sigla}' e fonte de API, nao portal — use POST /api/v1/folha/start",
            )
        secs.append(sec)
    ano_atual = datetime.now(timezone.utc).year
    ano_ini = req.ano_ini or ano_atual - 1
    ano_fim = req.ano_fim or ano_atual
    if ano_ini > ano_fim:
        raise HTTPException(400, "Ano inicial maior que o final")
    job_ids = []
    for sec in secs:
        if sec.tipo == "coleta":
            job = start_coleta_job(s, sec)
        elif sec.sigla in _FONTES_DATASET:
            job = start_dataset_job(
                s, _FONTES_DATASET[sec.sigla], ano_ini, 1, ano_fim, 12, None,
                req.force_full_scrape,
            )
        else:
            job = start_job_for_secretaria(s, sec, req.force_full_scrape, req.max_depth)
        job_ids.append(job.id)
    return JobStartResponse(job_ids=job_ids)


@router.get("/jobs/{job_id}/status", response_model=JobStatusOut)
def job_status(job_id: uuid.UUID, s: Session = Depends(get_session)):
    job = s.get(ScrapingJob, job_id)
    if job is None:
        raise HTTPException(404, "Job nao encontrado")
    counts = dict(
        s.execute(
            select(Documento.status_download, func.count())
            .where(Documento.job_id == job_id)
            .group_by(Documento.status_download)
        ).all()
    )
    return JobStatusOut(
        job_id=job.id,
        status=job.status,
        pdfs_descobertos=job.total_pdfs_encontrados,
        pdfs_baixados_sucesso=counts.get(DownloadStatus.SUCCESS, 0),
        pdfs_falhas=counts.get(DownloadStatus.FAILED, 0),
        sem_dados=counts.get(DownloadStatus.SEM_DADOS, 0),
    )


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: uuid.UUID, s: Session = Depends(get_session)):
    """Cancela um job em andamento. O que ja foi baixado fica; as tarefas que
    ainda estao na fila viram no-op. Documentos PENDING sao removidos para que
    uma nova execucao os redescubra (a dedup e por URL)."""
    for tentativa in range(3):
        try:
            return _cancela_job(s, job_id)
        except OperationalError:  # impasse com uma tarefa (o banco desfaz um dos lados)
            s.rollback()
            if tentativa == 2:
                raise
            time.sleep(0.2 * (tentativa + 1))


def _cancela_job(s: Session, job_id: uuid.UUID):
    # Trava na MESMA ordem das tarefas (documentos -> contador -> job): a tarefa
    # que esta gravando documentos termina antes (e eles sao limpos aqui) ou ve o
    # job cancelado e nao grava nada. Antes, documentos gravados logo depois do
    # cancelamento ficavam PENDING para sempre.
    s.execute(
        select(Documento.id)
        .where(Documento.job_id == job_id, Documento.status_download == DownloadStatus.PENDING)
        .with_for_update()
    ).all()
    s.execute(select(JobPending.job_id).where(JobPending.job_id == job_id).with_for_update()).first()
    job = s.execute(
        select(ScrapingJob).where(ScrapingJob.id == job_id).execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(404, "Job nao encontrado")
    if job.status != JobStatus.RUNNING:
        raise HTTPException(409, f"Job nao esta em andamento ({job.status.value})")
    job.status = JobStatus.CANCELLED
    job.completed_at = datetime.now(timezone.utc)
    # Pendentes que JA tinham arquivo (re-coleta forcada) voltam a SUCCESS —
    # antes eram apagados e o historico do arquivo ja baixado se perdia. Os que
    # estavam sendo refeitos por uma falha (tem o motivo gravado) voltam a FAILED,
    # para a falha continuar visivel e ser refeita depois.
    # (planilha gravada com anexos faltando tem 'erro' mas era SUCCESS: anexos_pendentes
    # nao nulo distingue)
    restaurados = 0
    era_sucesso = Documento.erro.is_(None) | Documento.anexos_pendentes.is_not(None)
    for volta_a, cond in ((DownloadStatus.SUCCESS, era_sucesso), (DownloadStatus.FAILED, ~era_sucesso)):
        restaurados += s.execute(
            update(Documento)
            .where(
                Documento.job_id == job_id,
                Documento.status_download == DownloadStatus.PENDING,
                Documento.minio_path.is_not(None),
                cond,
            )
            .values(status_download=volta_a)
        ).rowcount
    # os nunca baixados saem, para uma nova execucao redescobri-los (dedup por URL)
    removidos = s.execute(
        delete(Documento).where(
            Documento.job_id == job_id, Documento.status_download == DownloadStatus.PENDING
        )
    ).rowcount
    # paginas reservadas por este job (muitas nem foram lidas: as tarefas viraram
    # no-op) ficam livres — senao uma nova execucao as pularia por horas
    s.execute(delete(CrawledPage).where(CrawledPage.job_id == job_id))
    s.commit()
    if restaurados:
        log.info("Cancelamento do job %s: %d documentos ja baixados mantidos", job_id, restaurados)
    return {"job_id": job_id, "status": job.status, "pendentes_removidos": removidos}


class _SaidaZip(io.RawIOBase):
    """Destino do zipfile que so guarda os bytes ate o proximo pedaco ser
    enviado (o zip sai enquanto e montado; sem arquivo temporario)."""

    def __init__(self):
        super().__init__()
        self._partes: list[bytes] = []

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        self._partes.append(bytes(b))
        return len(b)

    def tira(self) -> bytes:
        out = b"".join(self._partes)
        self._partes.clear()
        return out


# zips montados ao mesmo tempo (cada um le o disco inteiro da tarefa)
_ZIPS = threading.BoundedSemaphore(config.ZIP_SIMULTANEOS)


class _ZipEmPartes:
    """Corpo do download: zip montado em partes de ate 1 MB lidas do disco. A
    vaga em _ZIPS e devolvida no fim, se o navegador desistir no meio ou se o
    envio nem comecar."""

    def __init__(self, chaves: list[str]):
        self.chaves = chaves
        self._livre = False

    def _devolve_vaga(self) -> None:
        if not self._livre:
            self._livre = True
            _ZIPS.release()

    def __del__(self):
        self._devolve_vaga()

    def __iter__(self):
        try:
            saida = _SaidaZip()
            with zipfile.ZipFile(saida, "w", allowZip64=True) as zf:
                for key in self.chaves:
                    caminho = storage.caminho(key)
                    try:
                        info = zipfile.ZipInfo.from_file(caminho, arcname=key)
                        arquivo = open(caminho, "rb")
                    except OSError:
                        log.warning("Arquivo ausente ao montar zip: %s", key)
                        continue
                    info.compress_type = zipfile.ZIP_DEFLATED if key.lower().endswith(".csv") else zipfile.ZIP_STORED
                    with arquivo, zf.open(info, "w") as destino:
                        for bloco in iter(lambda: arquivo.read(1024 * 1024), b""):
                            destino.write(bloco)
                            pedaco = saida.tira()
                            if pedaco:
                                yield pedaco
                    yield saida.tira()
            yield saida.tira()  # diretorio central do zip
        finally:
            self._devolve_vaga()


@router.get("/jobs/{job_id}/download")
def download_job(job_id: uuid.UUID, s: Session = Depends(get_session)):
    """Zip com todos os arquivos (PDF/CSV) ja baixados do job. Sai enquanto e
    montado: antes o zip inteiro era gravado num arquivo temporario antes do
    primeiro byte (o tamanho da tarefa em dobro no disco da API, e o navegador
    esperando). No maximo ZIP_SIMULTANEOS ao mesmo tempo (429 acima disso)."""
    job = s.get(ScrapingJob, job_id)
    if job is None:
        raise HTTPException(404, "Job nao encontrado")
    paths = s.execute(
        select(Documento.minio_path)
        .where(
            Documento.job_id == job_id,
            Documento.status_download == DownloadStatus.SUCCESS,
            Documento.minio_path.is_not(None),
        )
        .distinct()
    ).scalars().all()
    chaves = []
    for mp in paths:
        key = storage.chave(mp)
        if storage.existe(key):
            chaves.append(key)
        else:
            log.warning("Arquivo ausente ao montar zip: %s", key)
    if not chaves:
        raise HTTPException(404, "Esta tarefa ainda nao tem arquivos baixados")
    if not _ZIPS.acquire(blocking=False):
        raise HTTPException(429, "Já há downloads em .zip em andamento — tente de novo em alguns minutos",
                            headers={"Retry-After": "60"})
    return StreamingResponse(
        _ZipEmPartes(chaves), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="tarefa-{str(job_id)[:8]}.zip"'},
    )


@router.get("/jobs", response_model=list[JobListOut])
def list_jobs(limit: int = 20, s: Session = Depends(get_session)):
    rows = s.execute(
        select(ScrapingJob, Secretaria.sigla)
        .join(Secretaria, ScrapingJob.secretaria_id == Secretaria.id)
        .order_by(ScrapingJob.started_at.desc())
        .limit(limit)
    ).all()
    job_ids = [j.id for j, _ in rows]
    counts = {}
    if job_ids:
        for st, job_id, n in s.execute(
            select(Documento.status_download, Documento.job_id, func.count())
            .where(Documento.job_id.in_(job_ids))
            .group_by(Documento.job_id, Documento.status_download)
        ).all():
            counts.setdefault(job_id, {})[st] = n
    return [
        JobListOut(
            job_id=j.id,
            secretaria=sigla,
            status=j.status,
            tipo=j.tipo,
            pdfs_descobertos=j.total_pdfs_encontrados,
            pdfs_baixados_sucesso=counts.get(j.id, {}).get(DownloadStatus.SUCCESS, 0),
            pdfs_falhas=counts.get(j.id, {}).get(DownloadStatus.FAILED, 0),
            sem_dados=counts.get(j.id, {}).get(DownloadStatus.SEM_DADOS, 0),
            started_at=j.started_at,
            completed_at=j.completed_at,
        )
        for j, sigla in rows
    ]


@router.get("/overview", response_model=OverviewOut)
def overview(s: Session = Depends(get_session)):
    from app import broker

    docs = dict(
        s.execute(
            select(Documento.status_download, func.count()).group_by(Documento.status_download)
        ).all()
    )
    jobs = dict(
        s.execute(select(ScrapingJob.status, func.count()).group_by(ScrapingJob.status)).all()
    )
    ativas = s.execute(
        select(func.count(Secretaria.id)).where(Secretaria.is_ativa.is_(True))
    ).scalar_one()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    last_24h = {
        "documents_ok": s.execute(
            select(func.count(Documento.id)).where(
                Documento.status_download == DownloadStatus.SUCCESS,
                Documento.downloaded_at > cutoff,
            )
        ).scalar_one(),
        "documents_failed": s.execute(
            select(func.count(Documento.id)).where(
                Documento.status_download == DownloadStatus.FAILED,
                Documento.created_at > cutoff,
            )
        ).scalar_one(),
        "pages_crawled": s.execute(
            select(func.count(CrawledPage.url_hash)).where(CrawledPage.crawled_at > cutoff)
        ).scalar_one(),
    }
    return OverviewOut(
        queues=_cache_curto("filas", 10, broker.queue_depths),
        documents={k.value: v for k, v in docs.items()},
        jobs={k.value: v for k, v in jobs.items()},
        secretarias_ativas=ativas,
        last_24h=last_24h,
    )


def _tam(n) -> str:
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}".replace(".", ",")
        n /= 1024
    return ""


def _progresso_drive(job: ScrapingJob) -> dict:
    p = json.loads(job.progresso_json or "{}")
    feitos, total, vist = p.get("feitos") or 0, p.get("total") or 0, p.get("verificados") or 0
    fase = p.get("fase")
    if fase == "falhou":
        texto = "falhou: " + (p.get("erro") or "erro desconhecido")
    elif fase == "concluido":
        texto = f"{feitos} arquivo(s) novo(s) enviado(s) ({_tam(p.get('bytes'))}) · {vist} já estavam no Drive"
    elif fase == "enviando":
        texto = f"{feitos} de {total} arquivo(s) novo(s) enviados · {_tam(p.get('bytes'))} de {_tam(p.get('total_bytes'))}"
    else:
        texto = f"comparando com o Drive… {vist} arquivo(s) já estão lá"
    if p.get("erros"):
        texto += f" · {p['erros']} erro(s)"
    return {"feitos": feitos, "total": total, "texto": texto,
            "percentual": min(100, round(feitos * 100 / total, 1)) if total else None}


def _nome_tarefa(job: ScrapingJob, sigla: str) -> str:
    if job.tipo == "crawl":
        return f"{sigla} (varredura do portal)"
    if job.tipo == "coleta":
        return f"{sigla} (fonte de dados)"
    return _DATASET_PT.get(job.tipo, job.tipo)


@router.get("/resumo")
def resumo_painel(s: Session = Depends(get_session)):
    """Cards do topo do painel, em linguagem de quem usa: o que esta rodando e em
    que ponto, a fila de coletas, quanto ja esta guardado e quanto espaco sobra."""
    from app import broker

    rodando = s.execute(
        select(ScrapingJob, Secretaria.sigla)
        .join(Secretaria, Secretaria.id == ScrapingJob.secretaria_id)
        .where(ScrapingJob.status == JobStatus.RUNNING)
        .order_by(ScrapingJob.started_at)
    ).all()
    agora_lista = []
    for job, sigla in rodando:
        cont = dict(
            s.execute(
                select(Documento.status_download, func.count())
                .where(Documento.job_id == job.id)
                .group_by(Documento.status_download)
            ).all()
        )
        feitos = sum(v for k, v in cont.items() if k != DownloadStatus.PENDING)
        total = max(job.total_pdfs_encontrados or 0, sum(cont.values()))
        if job.tipo == "drive":
            pd = _progresso_drive(job)
            feitos, total = pd["feitos"], max(pd["total"], 1)
        agora_lista.append({
            "nome": _nome_tarefa(job, sigla),
            "feitos": feitos,
            "total": total,
            "percentual": min(100, round(feitos * 100 / total, 1)) if total else None,
            "desde": job.started_at.isoformat() if job.started_at else None,
        })

    fila = dict(s.execute(select(ColetaFila.status, func.count()).group_by(ColetaFila.status)).all())
    item_atual = s.execute(
        select(ColetaFila).where(ColetaFila.status == "RODANDO").order_by(ColetaFila.id).limit(1)
    ).scalar_one_or_none()
    total_fila = sum(fila.values())
    terminadas = sum(fila.get(k, 0) for k in ("CONCLUIDA", "FALHOU", "CANCELADA"))

    docs = dict(
        s.execute(select(Documento.status_download, func.count()).group_by(Documento.status_download)).all()
    )
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    ok_24h = s.execute(
        select(func.count(Documento.id)).where(
            Documento.status_download == DownloadStatus.SUCCESS, Documento.downloaded_at > cutoff
        )
    ).scalar_one()
    falhas_24h = s.execute(
        select(func.count(Documento.id)).where(
            Documento.status_download == DownloadStatus.FAILED, Documento.created_at > cutoff
        )
    ).scalar_one()
    filas = _cache_curto("filas", 10, broker.queue_depths)
    try:
        guardado = _cache_curto("resumo:arquivos", 60, storage.resumo)
    except OSError:
        guardado = {"arquivos": None, "bytes": None, "livre_bytes": None}

    return {
        "versao": config.APP_VERSION,
        "agora": agora_lista,
        "fila": {
            "total": total_fila,
            "terminadas": terminadas,
            "aguardando": fila.get("AGUARDANDO", 0),
            "falharam": fila.get("FALHOU", 0),
            "atual": _DATASET_PT.get(item_atual.dataset, item_atual.dataset) if item_atual else None,
            "posicao_atual": terminadas + 1 if item_atual else None,
        },
        "guardado": guardado,
        "ultimas_24h": {"baixados": ok_24h, "falhas": falhas_24h},
        "falhas": {  # mesma conta da lista de falhas (planilhas com anexos faltando entram)
            "total": docs.get(DownloadStatus.FAILED, 0)
            + s.execute(select(func.count(Documento.id)).where(so_anexos_faltando())).scalar_one(),
            "na_fila_de_erros": filas.get(config.Q_DEAD, -1),
        },
        "sem_dados": docs.get(DownloadStatus.SEM_DADOS, 0),
        "tecnico": {
            "fila_descoberta": filas.get(config.Q_DISCOVERY, -1),
            "fila_download": filas.get(config.Q_DOWNLOAD, -1),
            "fila_erros": filas.get(config.Q_DEAD, -1),
            "tarefas_rodando": len(rodando),
        },
    }


@router.get("/documents", response_model=Page[DocumentoOut])
def list_documents(
    secretaria_id: Optional[uuid.UUID] = None,
    status_download: Optional[DownloadStatus] = None,
    s: Session = Depends(get_session),
):
    # ordem de chegada: quando o arquivo foi baixado (ou, se ainda nao foi, quando foi encontrado)
    stmt = select(Documento).order_by(
        func.coalesce(Documento.downloaded_at, Documento.created_at).desc(), Documento.id
    )
    if secretaria_id:
        stmt = stmt.where(Documento.secretaria_id == secretaria_id)
    if status_download:
        stmt = stmt.where(Documento.status_download == status_download)
    return paginate(s, stmt)


@router.get("/secretarias", response_model=list[SecretariaOut])
def list_secretarias(s: Session = Depends(get_session)):
    return s.execute(select(Secretaria).order_by(Secretaria.sigla)).scalars().all()


@router.post("/secretarias", response_model=SecretariaOut, status_code=status.HTTP_201_CREATED)
def create_secretaria(req: SecretariaIn, s: Session = Depends(get_session)):
    sec = Secretaria(
        sigla=req.sigla.upper(),
        url_base=req.url_base,
        is_ativa=req.is_ativa,
        max_depth=req.max_depth,
        pdf_filtro=req.pdf_filtro,
    )
    s.add(sec)
    try:
        s.commit()
    except IntegrityError:
        s.rollback()
        raise HTTPException(409, f"Secretaria '{req.sigla}' ja existe")
    s.refresh(sec)
    return sec


@router.patch("/secretarias/{sec_id}", response_model=SecretariaOut)
def update_secretaria(sec_id: uuid.UUID, req: SecretariaUpdate, s: Session = Depends(get_session)):
    sec = s.get(Secretaria, sec_id)
    if sec is None:
        raise HTTPException(404, "Secretaria nao encontrada")
    dados = req.model_dump(exclude_unset=True)
    if dados.get("agendada") or "agenda_hora" in dados:
        if sec.tipo not in ("crawl", "coleta") and sec.sigla not in _FONTES_DATASET:
            raise HTTPException(
                400, f"'{sec.sigla}' nao pode ser agendada (so portais, fontes de coleta e o Diario Oficial)"
            )
    if dados.get("agendada") is None:
        dados.pop("agendada", None)
    if dados.get("agenda_hora") is None:
        dados.pop("agenda_hora", None)
    estava_agendada = sec.agendada
    for field, value in dados.items():
        setattr(sec, field, value)
    if sec.agendada and (not estava_agendada or "agenda_hora" in dados):
        # ligou a agenda ou mudou o horario: so vale a partir de agora
        sec.agendada_em = datetime.now(timezone.utc)
    s.commit()
    s.refresh(sec)
    return sec


def _site(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        return (urlsplit((url or "").replace("{page}", "1")).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def _com_cabecalhos_guardados(cfg: coleta.ColetaConfig, sec: Optional[Secretaria]) -> coleta.ColetaConfig:
    """O painel recebe os cabecalhos mascarados: o que volta com a mascara
    recebe o valor guardado na fonte (mesmo nome de cabecalho) — so se o
    endereco continua no mesmo site. Trocar o site e mandar a mascara entregaria
    a chave guardada a um servidor qualquer (no "Testar", na hora)."""
    dados = (sec.coleta or {}) if sec is not None else {}
    guardado = dados.get("cabecalhos", "")
    if coleta.MASCARA not in cfg.cabecalhos:
        return cfg
    antes = _site(dados.get("url") or (sec.url_base if sec is not None else ""))
    if guardado.strip() and _site(cfg.url) != antes:
        raise HTTPException(400, f"O endereço mudou de site ({antes or '?'} → {_site(cfg.url) or '?'}): "
                                 "digite de novo os valores dos cabeçalhos — os guardados só valem para o site antigo")
    try:
        return coleta.ColetaConfig(**{**cfg.model_dump(),
                                      "cabecalhos": coleta.restaura_cabecalhos(cfg.cabecalhos, guardado)})
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/coletas/testar")
def testar_coleta(cfg: coleta.ColetaConfig, fonte: Optional[uuid.UUID] = None,
                  s: Session = Depends(get_session)):
    """Pre-visualiza a coleta (1a pagina, sem gravar nada): colunas + primeiras linhas.
    `fonte` = id da fonte em edicao (os cabecalhos mascarados usam os guardados)."""
    sec = s.get(Secretaria, fonte) if fonte else None
    cfg = _com_cabecalhos_guardados(cfg, sec if sec is not None and sec.tipo == "coleta" else None)
    try:
        return coleta.testar(cfg)
    except Exception as exc:
        log.info("Teste de coleta falhou: %s", _sem_token(str(exc)))
        raise HTTPException(400, _erro_legivel(exc))


def _sem_token(texto: str) -> str:
    """Tira o token do Chrome headless (vai na URL do servico) das mensagens."""
    from app import http_client

    return http_client.sem_token(texto)


def _erro_legivel(exc: Exception) -> str:
    import httpx

    if isinstance(exc, httpx.HTTPStatusError):
        return _sem_token(f"O site respondeu HTTP {exc.response.status_code} para {exc.request.url}")
    if isinstance(exc, httpx.HTTPError):
        return _sem_token(f"Nao consegui acessar o site: {exc}")
    if isinstance(exc, ValueError) and "Expecting value" in str(exc):
        return "A resposta nao e JSON — se e uma pagina web, use o modo 'tabela HTML'"
    return _sem_token(str(exc))


def _destino_ok(cfg: coleta.ColetaConfig) -> None:
    try:
        coleta.checa_destino(coleta.primeiro_endereco(cfg))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/coletas/catalogo")
def catalogo_de_bases():
    """Bases publicas ja conferidas: as que tem coleta automatica vem com a
    configuracao pronta (o painel preenche o formulario); as outras, com o
    motivo e o jeito de obter os dados."""
    from app import catalogo_bases

    return catalogo_bases.lista()


@router.post("/coletas", response_model=SecretariaOut, status_code=status.HTTP_201_CREATED)
def create_coleta(req: ColetaIn, s: Session = Depends(get_session)):
    cfg = coleta.ColetaConfig(**req.model_dump(exclude={"sigla", "is_ativa"}))
    _destino_ok(cfg)
    sec = Secretaria(
        sigla=req.sigla.strip().upper(), url_base=cfg.url[:255], is_ativa=req.is_ativa,
        tipo="coleta", coleta_json=cfg.model_dump_json(),
    )
    s.add(sec)
    try:
        s.commit()
    except IntegrityError:
        s.rollback()
        raise HTTPException(409, f"Fonte '{req.sigla}' ja existe")
    s.refresh(sec)
    return sec


@router.put("/coletas/{sec_id}", response_model=SecretariaOut)
def update_coleta(sec_id: uuid.UUID, cfg: coleta.ColetaConfig, s: Session = Depends(get_session)):
    sec = s.get(Secretaria, sec_id)
    if sec is None or sec.tipo != "coleta":
        raise HTTPException(404, "Fonte de coleta nao encontrada")
    cfg = _com_cabecalhos_guardados(cfg, sec)
    _destino_ok(cfg)
    sec.url_base = cfg.url[:255]
    sec.coleta_json = cfg.model_dump_json()
    s.commit()
    s.refresh(sec)
    return sec


@router.delete("/secretarias/{sec_id}")
def delete_secretaria(sec_id: uuid.UUID, s: Session = Depends(get_session)):
    """Exclui a fonte e o historico dela no banco (jobs, documentos, paginas
    visitadas). Os arquivos ja baixados (MinIO e downloads/) NAO sao apagados."""
    sec = s.get(Secretaria, sec_id)
    if sec is None:
        raise HTTPException(404, "Secretaria nao encontrada")
    if sec.tipo not in ("crawl", "coleta") or sec.sigla in _FONTES_DATASET:
        raise HTTPException(400, f"'{sec.sigla}' e uma fonte do sistema — nao pode ser excluida")
    rodando = s.execute(
        select(func.count(ScrapingJob.id)).where(
            ScrapingJob.secretaria_id == sec_id, ScrapingJob.status == JobStatus.RUNNING
        )
    ).scalar_one()
    if rodando:
        raise HTTPException(409, "Ha tarefa em andamento — cancele antes de excluir")
    job_ids = select(ScrapingJob.id).where(ScrapingJob.secretaria_id == sec_id)
    n_docs = s.execute(delete(Documento).where(Documento.secretaria_id == sec_id)).rowcount
    s.execute(delete(JobPending).where(JobPending.job_id.in_(job_ids)))
    s.execute(delete(UnidadeFeita).where(UnidadeFeita.job_id.in_(job_ids)))
    s.execute(delete(CrawledPage).where(CrawledPage.job_id.in_(job_ids)))
    s.execute(delete(ScrapingJob).where(ScrapingJob.secretaria_id == sec_id))
    s.delete(sec)
    try:
        s.commit()
    except IntegrityError:
        # documento de OUTRA fonte ainda aponta pra uma tarefa desta (re-coleta
        # forcada da mesma URL) — antes virava erro 500 sem explicacao
        s.rollback()
        raise HTTPException(
            409,
            f"Nao foi possivel excluir {sec.sigla}: ha documentos de outra fonte "
            "ligados as tarefas dela. Desative a fonte em vez de excluir.",
        )
    return {"excluida": sec.sigla, "documentos_removidos": n_docs}


# ---------- falhas: ver, refazer e descartar pelo painel ----------

SEM_MOTIVO = "Sem detalhe (falha anterior ao registro de motivos)"


def _nome_fonte(chave: str) -> str:
    return _DATASET_PT.get(chave, chave)


@router.get("/falhas")
def listar_falhas(s: Session = Depends(get_session)):
    """Falhas agrupadas por fonte e motivo, com as mais recentes como exemplo."""
    rows = s.execute(
        select(Documento.url_origem, Documento.erro, Documento.created_at, Secretaria.sigla,
               Documento.anexos_pendentes)
        .join(Secretaria, Secretaria.id == Documento.secretaria_id)
        .where(or_(Documento.status_download == DownloadStatus.FAILED, so_anexos_faltando()))
        .order_by(Documento.created_at.desc())
    ).all()
    grupos: dict = {}
    for url, erro, quando, sigla, pendentes in rows:
        fonte = fonte_do_documento(url, sigla)
        motivo = (erro or "")[:90]
        g = grupos.setdefault((fonte, motivo), {
            "fonte": fonte, "fonte_nome": _nome_fonte(fonte),
            "motivo": motivo, "motivo_texto": erro or SEM_MOTIVO,
            "permanente": falha_permanente(erro, pendentes),
            "quantidade": 0, "exemplos": [],
        })
        g["quantidade"] += 1
        if len(g["exemplos"]) < 3:
            g["exemplos"].append({"url": url, "quando": quando.isoformat() if quando else None})
    lista = sorted(grupos.values(), key=lambda g: (-g["quantidade"], g["fonte_nome"]))
    permanentes = sum(g["quantidade"] for g in lista if g["permanente"])
    from app import broker
    return {
        # paginas de portal (e outras tarefas) que esgotaram as tentativas
        "fila_erros": _cache_curto("filas", 10, broker.queue_depths).get(config.Q_DEAD, -1),
        "total": len(rows),
        "permanentes": permanentes,
        "refaziveis": len(rows) - permanentes,
        "grupos": lista,
    }


class FalhasAcao(BaseModel):
    fonte: Optional[str] = None
    motivo: Optional[str] = None       # prefixo do motivo do grupo ("" = sem motivo)
    incluir_permanentes: bool = False  # refazer: tenta ate os links quebrados
    so_permanentes: bool = False       # descartar: so links quebrados / nao-PDF


@router.post("/falhas/refazer")
def refazer(req: FalhasAcao, s: Session = Depends(get_session)):
    """Tenta de novo as falhas numa tarefa nova (aparece em 'Coleta agora').
    A fila de erros tambem e esvaziada: paginas voltam para a fila, documentos
    entram nesta tarefa."""
    reenviadas = requeue_dead_letters(limit=100000, pular_documentos=True)
    job, n, sem_como = refazer_falhas(s, req.fonte, req.motivo, req.incluir_permanentes)
    return {"job_id": str(job.id) if job else None, "refeitos": n,
            "sem_como_refazer": sem_como, "paginas_reenviadas": reenviadas}


@router.post("/falhas/descartar")
def descartar(req: FalhasAcao, s: Session = Depends(get_session)):
    """Tira falhas da lista (nao contam mais e nao sao refeitas)."""
    n = descartar_falhas(s, req.fonte, req.motivo, req.so_permanentes)
    return {"descartadas": n}


@router.post("/falhas/descartar-paginas")
def descartar_paginas():
    """Tira da fila de erros as paginas de portal que nao responderam."""
    _CACHE_CURTO.pop("filas", None)
    return {"descartadas": descartar_paginas_fila_erros()}


# ---------- Google Drive: conectar a conta e enviar ----------


class DadosAutoIn(BaseModel):
    ativa: Optional[bool] = None
    datasets: Optional[list[str]] = None
    frequencia: Optional[str] = None
    frequencias: Optional[dict[str, str]] = None  # {dado: frequencia}; vazio = usa a padrao
    hora: Optional[str] = None


def _dados_auto_out() -> dict:
    cfg = auto_dados.carregar()
    return {**cfg, "sugestao_diaria": [s for s in auto_dados.SUGESTAO_DIARIA if s in transparencia.DATASETS],
            "disponiveis": [
        {"slug": s, "nome": _DATASET_PT.get(s) or s.replace("_", " "), "granularidade": spec.granularity}
        for s, spec in transparencia.DATASETS.items()
    ]}


@router.get("/dados-automaticos")
def dados_auto_estado():
    return _dados_auto_out()


@router.put("/dados-automaticos")
def dados_auto_salvar(req: DadosAutoIn):
    try:
        auto_dados.salvar(req.model_dump(exclude_none=True), set(transparencia.DATASETS))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return _dados_auto_out()


class NotificacaoIn(BaseModel):
    ativa: Optional[bool] = None
    destinatarios: Optional[str] = None  # "a@x.com, b@y.com"
    smtp_host: Optional[str] = None
    smtp_porta: Optional[int] = None
    smtp_usuario: Optional[str] = None
    smtp_senha: Optional[str] = None  # vazio = mantem a atual
    remetente: Optional[str] = None
    url_painel: Optional[str] = None


@router.get("/notificacoes")
def notificacoes_estado():
    return notificacoes.publico(notificacoes.carregar())


@router.put("/notificacoes")
def notificacoes_salvar(req: NotificacaoIn, s: Session = Depends(get_session)):
    antes = notificacoes.carregar()["ativa"]
    try:
        novo = notificacoes.salvar(req.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if novo["ativa"] and not antes:
        marcar_como_avisados(s)  # so o que chegar de agora em diante
    return notificacoes.publico(novo)


@router.post("/notificacoes/testar")
def notificacoes_testar():
    cfg = notificacoes.carregar()
    if not cfg["destinatarios"] or not cfg["smtp_host"]:
        raise HTTPException(400, "Preencha os destinatários e o servidor de e-mail e salve primeiro")
    try:
        notificacoes.enviar(cfg, "Teste do aviso de arquivos novos",
                            "Se você recebeu este e-mail, o aviso de arquivos novos está funcionando.")
    except Exception as exc:
        raise HTTPException(502, f"Não consegui enviar: {exc}")
    return {"enviado_para": cfg["destinatarios"]}


class DriveToken(BaseModel):
    token: str


class DriveEnvio(BaseModel):
    link: str
    subpasta: str = ""


@router.get("/drive")
def drive_estado(s: Session = Depends(get_session)):
    try:
        pastas = sorted(p.name for p in storage.raiz().iterdir()
                        if p.is_dir() and not p.name.startswith((".", "_")))
    except OSError:
        pastas = []
    ult = s.execute(
        select(ScrapingJob).where(ScrapingJob.tipo == "drive").order_by(ScrapingJob.started_at.desc()).limit(1)
    ).scalar_one_or_none()
    ultimo = None
    if ult:
        ultimo = {"situacao": ult.status.value, "texto": _progresso_drive(ult)["texto"],
                  "iniciada_em": ult.started_at.isoformat() if ult.started_at else None,
                  "concluida_em": ult.completed_at.isoformat() if ult.completed_at else None}
    return {"conectado": drive_conectado(), "pastas": pastas, "ultimo": ultimo}


@router.post("/drive/conectar")
def drive_conectar(req: DriveToken):
    try:
        salvar_conexao_drive(req.token)
    except json.JSONDecodeError:
        raise HTTPException(400, "Código inválido: copie o texto inteiro, de { até }")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"conectado": True}


@router.post("/drive/desconectar")
def drive_desconectar():
    desconectar_drive()
    return {"conectado": False}


@router.post("/drive/enviar", status_code=status.HTTP_202_ACCEPTED)
def drive_enviar(req: DriveEnvio, s: Session = Depends(get_session)):
    if not drive_conectado():
        raise HTTPException(400, "Conecte a conta Google primeiro (em “Conectar conta Google”)")
    pasta_id = pasta_drive_do_link(req.link)
    if not pasta_id:
        raise HTTPException(400, "Link inválido: cole o link da PASTA do Drive (…/drive/folders/…)")
    try:
        sub = storage.subpasta_visivel(req.subpasta)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if sub and not storage.caminho(sub).is_dir():
        raise HTTPException(400, f"A pasta '{sub}' não existe nos arquivos guardados")
    rodando = s.execute(select(func.count(ScrapingJob.id)).where(
        ScrapingJob.tipo == "drive", ScrapingJob.status == JobStatus.RUNNING)).scalar_one()
    if rodando:
        raise HTTPException(409, "Já há um envio para o Drive em andamento — espere terminar ou cancele")
    job = start_envio_drive(s, pasta_id, sub)
    return {"job_id": str(job.id)}


def _ultima_versao() -> dict:
    import httpx

    r = httpx.get(f"https://api.github.com/repos/{config.GITHUB_REPO}/releases/latest",
                  timeout=8, headers={"Accept": "application/vnd.github+json"})
    r.raise_for_status()
    d = r.json()
    return {"ultima": d["tag_name"].lstrip("v"), "url": d["html_url"], "publicada_em": d.get("published_at")}


def _semver(v: str):
    try:
        return tuple(int(x) for x in v.split("."))
    except ValueError:
        return None


@router.get("/versao")
def versao():
    """Versao em uso x ultima publicada no GitHub (consulta guardada por 1 h)."""
    atual = config.APP_VERSION
    try:
        info = _cache_curto("versao:ultima", 3600, _ultima_versao)
    except Exception:
        return {"atual": atual, "ultima": None, "nova_disponivel": False}
    a, u = _semver(atual), _semver(info["ultima"])
    return {"atual": atual, **info, "nova_disponivel": bool(a and u and u > a)}


@router.post("/dead-letters/requeue")
def requeue_dead(limit: int = 100):
    """Republica mensagens da q.dead na fila original (novo ciclo de retries)."""
    n = requeue_dead_letters(limit=limit)
    return {"requeued": n}


@router.get("/documents/{doc_id}/file")
def document_file(doc_id: uuid.UUID, download: bool = False, s: Session = Depends(get_session)):
    """Faz proxy do arquivo guardado no MinIO (evita presigned URL com host interno)."""
    doc = s.get(Documento, doc_id)
    if doc is None or not doc.minio_path:
        raise HTTPException(404, "Documento nao baixado")
    key = storage.chave(doc.minio_path)
    if not storage.existe(key):
        raise HTTPException(404, "Arquivo nao esta mais na pasta de downloads")
    filename = key.rsplit("/", 1)[-1]
    media_type = {".csv": "text/csv", ".zip": "application/zip",
                  ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}.get(
        os.path.splitext(filename.lower())[1], "application/pdf")
    return FileResponse(
        storage.caminho(key),
        media_type=media_type,
        filename=filename,
        content_disposition_type="attachment" if download else "inline",
    )


_OPCOES_OK: dict = {}  # ultimo resultado bom por (dataset, ano, mes) — serve se a API cair


@router.get("/transparencia/opcoes", response_model=FolhaOpcoesOut)
@router.get("/folha/opcoes", response_model=FolhaOpcoesOut)
def transparencia_opcoes(
    dataset: str = "folha", ano: Optional[int] = None, mes: Optional[int] = None
):
    """Periodos publicados + orgaos disponiveis do dataset
    (ultimo periodo com dados, ou o periodo informado)."""
    spec = transparencia.get_spec(dataset)
    if spec is None:
        raise HTTPException(
            400, f"Dataset '{dataset}' desconhecido — {sorted(transparencia.DATASETS)}"
        )
    try:
        periodos = spec.list_periods()
        if ano and mes:
            orgaos = spec.list_orgaos(ano, mes)
        else:
            orgaos = []
            if not periodos:
                # datasets snapshot: sem periodo — orgaos independem de competencia
                orgaos = spec.list_orgaos(0, 0)
            for p in reversed(periodos[-6:]):
                orgaos = spec.list_orgaos(p["ano"], p.get("mes") or 0)
                if orgaos:
                    break
    except Exception:
        log.exception("Falha ao consultar opcoes do dataset %s", dataset)
        antigo = _OPCOES_OK.get((dataset, ano, mes))
        if antigo is not None:
            return antigo  # ultima resposta boa (API fora do ar agora)
        raise HTTPException(
            502, f"API de '{dataset}' indisponivel no momento — tente de novo em instantes"
        )
    out = FolhaOpcoesOut(periodos=periodos, orgaos=orgaos)
    _OPCOES_OK[(dataset, ano, mes)] = out
    return out


@router.get("/transparencia/orgaos-extras")
def transparencia_orgaos_extras():
    """Orgaos dos portais proprios (TJPA, DPE, ALEPA, TCM, MPPA, SIGPLAN): entram
    na lista de 'todos os datasets' do painel junto com os do Executivo."""
    return transparencia.orgaos_extras()


@router.post("/transparencia/start", status_code=status.HTTP_202_ACCEPTED)
@router.post("/folha/start", status_code=status.HTTP_202_ACCEPTED)
def transparencia_start(req: FolhaStartRequest, s: Session = Depends(get_session)):
    """Dispara a coleta de um dataset na API da transparencia.

    Cada mes do intervalo vira um CSV em downloads/<dataset>/<ano>/<mes>/."""
    if req.dataset == "*":
        # um job por dataset, mesmo periodo/orgaos — cada dataset resolve
        # a granularidade e as siglas proprias no discover
        if (req.ano_ini, req.mes_ini) > (req.ano_fim, req.mes_fim):
            raise HTTPException(400, "Periodo inicial maior que o final")
        jobs = [
            start_dataset_job(
                s, slug, req.ano_ini, req.mes_ini, req.ano_fim, req.mes_fim,
                orgs, req.force,
            )
            for slug, orgs in transparencia.plano_todos(req.orgaos or None)
        ]
        return {"job_ids": [str(j.id) for j in jobs]}
    if transparencia.get_spec(req.dataset) is None:
        raise HTTPException(
            400, f"Dataset '{req.dataset}' desconhecido — {sorted(transparencia.DATASETS)}"
        )
    if (req.ano_ini, req.mes_ini) > (req.ano_fim, req.mes_fim):
        raise HTTPException(400, "Periodo inicial maior que o final")
    job = start_dataset_job(
        s, req.dataset, req.ano_ini, req.mes_ini, req.ano_fim, req.mes_fim,
        req.orgaos or None, req.force,
    )
    return {"job_id": job.id}


# ---------- fila automatica de coletas (uma por vez) ----------


@router.get("/fila")
def listar_fila(s: Session = Depends(get_session)):
    itens = s.execute(select(ColetaFila).order_by(ColetaFila.id)).scalars().all()
    out = []
    for i in itens:
        orgaos = json.loads(i.orgaos_json) if i.orgaos_json else None
        out.append({
            "id": i.id,
            "dataset": i.dataset,
            "nome": _DATASET_PT.get(i.dataset, i.dataset),
            "periodo": (
                "sem período (inventário atual)"
                if getattr(transparencia.get_spec(i.dataset), "granularity", "") == "snapshot"
                else f"{i.ano_ini}-{i.mes_ini:02d} a {i.ano_fim}-{i.mes_fim:02d}"
            ),
            "orgaos": "todos" if not orgaos else ", ".join(orgaos[:5]) + (f" +{len(orgaos) - 5}" if len(orgaos) > 5 else ""),
            "recoletar": i.force,
            "status": i.status,
            "job_id": str(i.job_id) if i.job_id else None,
            "erro": i.erro,
            "iniciada_em": i.iniciada_em.isoformat() if i.iniciada_em else None,
            "concluida_em": i.concluida_em.isoformat() if i.concluida_em else None,
        })
    return out


@router.post("/fila", status_code=status.HTTP_201_CREATED)
def enfileirar(req: FolhaStartRequest, s: Session = Depends(get_session)):
    """Poe coletas na fila automatica. dataset '*' = um item por dataset
    (os mesmos de 'todos os datasets'), executados um depois do outro."""
    if (req.ano_ini, req.mes_ini) > (req.ano_fim, req.mes_fim):
        raise HTTPException(400, "Periodo inicial maior que o final")
    if req.dataset == "*":
        plano = transparencia.plano_todos(req.orgaos or None)
    elif transparencia.get_spec(req.dataset) is not None:
        plano = [(req.dataset, req.orgaos or None)]
    else:
        raise HTTPException(400, f"Dataset '{req.dataset}' desconhecido")
    slugs = [slug for slug, _ in plano]
    for slug, orgs in plano:
        s.add(ColetaFila(
            dataset=slug, ano_ini=req.ano_ini, mes_ini=req.mes_ini,
            ano_fim=req.ano_fim, mes_fim=req.mes_fim,
            orgaos_json=json.dumps(orgs, ensure_ascii=False) if orgs else None, force=req.force,
        ))
    s.commit()
    try:
        avancar_fila.apply_async()  # comeca ja, sem esperar o proximo minuto
    except Exception:
        log.warning("Fila: nao consegui acionar agora — o Beat aciona em ate 1 minuto")
    return {"adicionados": len(slugs)}


@router.delete("/fila/{item_id}")
def remover_da_fila(item_id: int, s: Session = Depends(get_session)):
    item = s.get(ColetaFila, item_id)
    if item is None:
        raise HTTPException(404, "Item nao encontrado")
    if item.status == "RODANDO":
        raise HTTPException(409, "Esta coleta esta rodando — cancele a tarefa no progresso; a fila segue para a proxima")
    s.delete(item)
    s.commit()
    return {"removido": item_id}


@router.post("/fila/esvaziar")
def esvaziar_fila(s: Session = Depends(get_session)):
    """Tira da fila tudo o que AINDA NAO comecou (a que esta rodando continua —
    para ela, use cancelar no progresso)."""
    n = s.execute(delete(ColetaFila).where(ColetaFila.status == "AGUARDANDO")).rowcount
    s.commit()
    return {"removidos": n}


@router.post("/fila/limpar")
def limpar_fila(s: Session = Depends(get_session)):
    """Tira da lista os itens ja terminados (concluidos, com falha ou cancelados)."""
    n = s.execute(
        delete(ColetaFila).where(ColetaFila.status.in_(("CONCLUIDA", "FALHOU", "CANCELADA")))
    ).rowcount
    s.commit()
    return {"removidos": n}


@router.get("/progresso/diario")
def progresso_diario(s: Session = Depends(get_session)):
    return _dados_diario(s)


def _dados_diario(s: Session, anos_filtro: Optional[list] = None):
    """Progresso do download do Diario Oficial (IOEPA): PDFs ja guardados na
    pasta de downloads por ano x edicoes publicadas no site da IOEPA (total do ano).
    anos_filtro: considera so esses anos (progresso de UMA tarefa)."""
    from app import datasets

    prefixo = "IOEPA/diario_oficial/documentos/"

    def _conta() -> dict[int, int]:
        out: dict[int, int] = {}
        for key in storage.listar(prefixo.rstrip("/")):
            partes = key[len(prefixo):].split("/")
            if len(partes) >= 2 and partes[0].isdigit():
                out[int(partes[0])] = out.get(int(partes[0]), 0) + 1
        return out

    try:
        contagem = _cache_curto("diario:contagem", 20, _conta)
    except OSError:
        log.exception("Falha ao listar o diario na pasta de downloads")
        raise HTTPException(502, "Pasta de downloads indisponivel no momento")

    anos = []
    for ano in sorted(contagem):
        if anos_filtro and ano not in anos_filtro:
            continue
        try:
            total = len(datasets._diario_edicoes(ano))
        except Exception:
            total = None
        baixados = contagem[ano]
        anos.append({
            "ano": ano,
            "baixados": baixados,
            "total": total,
            "percentual": min(100, round(baixados * 100 / total, 1)) if total else None,
        })
    soma_b = sum(a["baixados"] for a in anos)
    soma_t = sum(a["total"] or 0 for a in anos)
    job = s.execute(
        select(ScrapingJob)
        .where(ScrapingJob.tipo == "diario_oficial")
        .order_by(ScrapingJob.started_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    return {
        "anos": anos,
        "baixados": soma_b,
        "total": soma_t,
        "percentual": min(100, round(soma_b * 100 / soma_t, 1)) if soma_t else None,
        "situacao": job.status.value if job else None,
    }


_DATASET_PT = {
    "folha": "Folha de pagamento", "despesas": "Despesas", "empenhos": "Notas de empenho",
    "receitas": "Receitas", "diarias": "Diárias", "transf_recursos": "Transferência de recursos",
    "suprimento": "Suprimento de fundos", "obras": "Obras", "areas": "Áreas temáticas",
    "bens_moveis": "Bens móveis", "bens_imoveis": "Bens imóveis",
    "transf_voluntarias": "Convênios", "licitacoes": "Licitações (convênios)",
    "pncp_contratos": "Contratos PNCP", "diario_oficial": "Diário Oficial (IOEPA)",
    "tjpa_folha": "Folha do TJPA (Tribunal de Justiça)",
    "tjpa_licitacoes": "Licitações do TJPA",
    "tjpa_empenhos": "Empenhos do TJPA, FRJ e FRC",
    "sigplan_convenios_entidades": "SIGPLAN — Convênios e repasses com entidades",
    "sigplan_convenios_prefeituras": "SIGPLAN — Convênios e repasses com prefeituras",
    "sigplan_convenios_pref_obras": "SIGPLAN — Convênios e repasses com prefeituras — obras",
    "sigplan_convenios_pref_obras_sf": "SIGPLAN — Convênios e repasses com prefeituras — obras (sem função)",
    "sigplan_acoes": "SIGPLAN — Ações previstas e realizadas",
    "sigplan_invest_obras": "SIGPLAN — Investimentos realizados — obras",
    "sigplan_invest_obras_sf": "SIGPLAN — Investimentos realizados — obras (sem função)",
    "sigplan_invest_equipamentos": "SIGPLAN — Investimentos realizados — equipamentos",
    "sigplan_programas_ano": "SIGPLAN — Valores previstos e realizados por programa — ano",
    "sigplan_programas_ppa": "SIGPLAN — Valores previstos e realizados por programa — PPA",
    "dpepa_folha": "Folha da Defensoria (DPE-PA)", "dpepa_despesas": "Despesas por empenho da Defensoria",
    "dpepa_receitas": "Receitas da Defensoria", "dpepa_licitacoes": "Licitações da Defensoria",
    "dpepa_convenios": "Convênios da Defensoria", "dpepa_contratos": "Contratos da Defensoria",
    "alepa_folha": "Folha da ALEPA (SIGEP)",
    "alepa_quadro_pessoal": "Quadro de pessoal da ALEPA", "alepa_estagiarios": "Estagiários da ALEPA",
    "alepa_diarias": "Diárias da ALEPA", "alepa_receitas": "Receitas (repasses) da ALEPA",
    "alepa_despesas": "Despesas por empenho da ALEPA",
    "alepa_pagamentos": "Pagamentos da ALEPA (ordem cronológica)",
    "alepa_verba_indenizatoria": "Verba indenizatória da ALEPA",
    "alepa_diarias_deputados": "Diárias dos deputados (ALEPA)",
    "alepa_contratos": "Contratos da ALEPA",
    "alepa_licitacoes": "Licitações da ALEPA",
    "alepa_terceirizados": "Terceirizados da ALEPA",
    "alepa_obras": "Obras da ALEPA",
    "tcm_folha": "Folha do TCM-PA (Tribunal de Contas dos Municípios)",
    "tcm_empenhos": "Notas de empenho do TCM-PA",
    "tcm_despesas": "Despesas por empenho do TCM-PA", "tcm_diarias": "Diárias do TCM-PA",
    "tcm_pagamentos": "Pagamentos do TCM-PA (ordem cronológica)",
    "tcm_receitas": "Receitas do TCM-PA",
    "mppa_folha": "Folha do MPPA",
    "mppa_empenhos": "Empenhos e pagamentos por favorecido do MPPA",
    "mppa_pagamentos": "Pagamentos do MPPA (ordem cronológica)",
    "mppa_diarias": "Diárias e passagens do MPPA",
    "mppa_despesas": "Despesas por classificação do MPPA",
    "mppa_receitas": "Receitas próprias do MPPA",
    "empenhos_ug": "Empenhos por unidade gestora", "despesas_ug": "Despesas por unidade gestora",
    "refazer": "Nova tentativa das falhas",
    "drive": "Envio para o Google Drive",
}


def _parse_unidade(url: str):
    """'transparencia://folha/2025/03/SEDUC' -> ('2025/03', 'SEDUC').
    Sem sufixo de orgao => None (= todos os orgaos)."""
    partes = url.split("://", 1)[-1].split("/")[1:]
    if partes and partes[0] == "snapshot":
        return "snapshot", "/".join(partes[1:]) or None
    if (len(partes) >= 2 and len(partes[0]) == 4 and partes[0].isdigit()
            and len(partes[1]) == 2 and partes[1].isdigit()):
        return "/".join(partes[:2]), "/".join(partes[2:]) or None
    if partes:
        return partes[0], "/".join(partes[1:]) or None
    return "", None


@router.get("/progresso/tarefas")
def progresso_tarefas(s: Session = Depends(get_session)):
    """Tarefas em andamento (e as concluidas ha pouco) com fonte, descricao e
    progresso — crawl por secretaria ou dataset (um ou todos os orgaos)."""
    limite = datetime.now(timezone.utc) - timedelta(hours=24)
    jobs = s.execute(
        select(ScrapingJob, Secretaria.sigla)
        .join(Secretaria, Secretaria.id == ScrapingJob.secretaria_id)
        .where(
            (ScrapingJob.status == JobStatus.RUNNING)
            | ((ScrapingJob.completed_at >= limite) & (ScrapingJob.status != JobStatus.CANCELLED))
        )
        .order_by(ScrapingJob.started_at.desc())
        .limit(30)
    ).all()

    tarefas = []
    for job, sigla in jobs:
        cont = dict(
            s.execute(
                select(Documento.status_download, func.count())
                .where(Documento.job_id == job.id)
                .group_by(Documento.status_download)
            ).all()
        )
        ok = cont.get(DownloadStatus.SUCCESS, 0)
        falhas = cont.get(DownloadStatus.FAILED, 0)
        sem_dados = cont.get(DownloadStatus.SEM_DADOS, 0)
        total = max(job.total_pdfs_encontrados or 0, sum(cont.values()))
        feitos = ok + falhas + sem_dados + cont.get(DownloadStatus.DESCARTADO, 0)
        rodando = job.status == JobStatus.RUNNING
        if job.status == JobStatus.COMPLETED and not cont.get(DownloadStatus.PENDING, 0):
            # terminou e nada ficou pendente: o 'encontrado' que nao virou documento (ja
            # existia em outra tarefa) nao pode deixar a barra em 99% de uma tarefa concluida
            total = feitos
        t = {
            "job_id": str(job.id),
            "situacao": job.status.value,
            "tipo": job.tipo,
            "concluidos": feitos,
            "falhas": falhas,
            "sem_dados": sem_dados,
            "ja_existiam": job.ja_existiam or 0,
            "baixados": ok,  # a barra fica vermelha se a tarefa terminou sem baixar nada
            "total": total,
            "detalhes": [],
            "iniciada_em": job.started_at.isoformat() if job.started_at else None,
            "concluida_em": job.completed_at.isoformat() if job.completed_at else None,
        }
        if job.tipo == "drive":
            pd = _progresso_drive(job)
            t["fonte"] = _DATASET_PT["drive"]
            sub = json.loads(job.progresso_json or "{}").get("subpasta")
            t["descricao"] = f"pasta {sub}" if sub else "todos os arquivos"
            t.update(concluidos=pd["feitos"], total=pd["total"], percentual=pd["percentual"],
                     texto=pd["texto"], falhas=0, baixados=None)
        elif job.tipo == "refazer":
            t["fonte"] = _DATASET_PT["refazer"]
            t["descricao"] = f"{total} item(ns) com falha tentados de novo"
            t["percentual"] = min(100, round(feitos * 100 / total, 1)) if total else None
            t["texto"] = f"{feitos} de {total} refeitos" + (f" · {ok} recuperados" if ok else "")
        elif job.tipo == "crawl":
            t["fonte"] = sigla
            t["descricao"] = "varredura do site (PDFs)"
            t["percentual"] = min(100, round(feitos * 100 / total, 1)) if total else None
            t["texto"] = (
                f"{feitos} de {total} PDFs encontrados" + (" até agora — ainda descobrindo" if rodando else "")
                if total else ("procurando PDFs…" if rodando else "nenhum PDF novo")
            )
        elif job.tipo == "coleta":
            t["fonte"] = sigla
            t["descricao"] = "coleta de dados (CSV)"
            t["percentual"] = 100 if feitos else None
            t["texto"] = (
                "coletando…" if rodando
                else (
                    "arquivo gerado (ou idêntico ao anterior)" if ok
                    else "o site respondeu sem nenhum registro" if sem_dados
                    else "falhou"
                )
            )
            if ok and not rodando:
                try:
                    aviso = json.loads(job.progresso_json or "{}").get("aviso")
                except (ValueError, AttributeError):
                    aviso = None
                if aviso:
                    t["texto"] += f" · atenção: {aviso}"
        else:
            urls = s.execute(
                select(Documento.url_origem).where(Documento.job_id == job.id).limit(3000)
            ).scalars().all()
            periodos, orgaos = set(), set()
            for u in urls:
                chave, org = _parse_unidade(u)
                if chave:
                    periodos.add(chave)
                if org:
                    orgaos.update(org.split("+"))
            ordenados = sorted(orgaos)
            quais = (
                "todos os órgãos" if not ordenados
                else ", ".join(ordenados[:6]) + (f" +{len(ordenados) - 6}" if len(ordenados) > 6 else "")
            )
            per = sorted(periodos)
            periodo = "" if not per else (per[0] if len(per) == 1 else f"{per[0]} a {per[-1]}")
            t["fonte"] = _DATASET_PT.get(job.tipo, job.tipo)
            t["descricao"] = quais + (f" · {periodo}" if periodo else "")
            t["percentual"] = min(100, round(feitos * 100 / total, 1)) if total else None
            t["texto"] = (
                f"{feitos} de {total} partes concluídas"
                if total else ("descobrindo períodos…" if rodando else "nada novo para coletar")
            )
            if job.tipo == "diario_oficial":
                if not ordenados:
                    t["descricao"] = "IOEPA" + (f" · {periodo}" if periodo else "")
                anos_job = sorted({int(p[:4]) for p in periodos if p[:4].isdigit()})
                if anos_job:
                    d = _dados_diario(s, anos_job)
                    t["percentual"] = d["percentual"]
                    t["concluidos"], t["total"] = d["baixados"], d["total"]
                    t["detalhes"] = d["anos"]
                    t["texto"] = f"{d['baixados']} de {d['total']} edições baixadas"
                elif not rodando:
                    # tarefa antiga cujos anos foram reassumidos por uma rodada mais nova
                    t["percentual"] = 100 if job.status == JobStatus.COMPLETED else None
                    t["texto"] = "concluída (os anos dela foram refeitos em uma rodada mais nova)"
        if job.tipo != "drive" and job.status == JobStatus.FAILED:
            # o motivo gravado pela tarefa (site fora do ar, tempo esgotado, parou
            # sem terminar...) — antes a falha aparecia como "concluida, nada novo"
            try:
                erro = json.loads(job.progresso_json or "{}").get("erro")
            except (ValueError, AttributeError):
                erro = None
            if erro:
                t["texto"] = f"falhou: {erro}"
        tarefas.append(t)

    em_curso = [t for t in tarefas if t["situacao"] == "RUNNING"]
    soma_total = sum(t["total"] for t in em_curso)
    soma_feito = sum(t["concluidos"] for t in em_curso)
    return {
        "tarefas": tarefas,
        "geral": {
            "tarefas_rodando": len(em_curso),
            "concluidos": soma_feito,
            "total": soma_total,
            "percentual": min(100, round(soma_feito * 100 / soma_total, 1)) if soma_total else None,
        },
    }
 



# ---------------------------------------------------------------- relatorio
_SITUACOES_REL = ("SUCCESS", "SEM_DADOS", "FAILED", "PENDING")


def _periodo(chave: str):
    """'2025/03' -> (2025, 3); '2025' -> (2025, None); snapshot/intervalo -> None."""
    p = (chave or "").split("/")
    if len(p) == 2 and p[0].isdigit() and p[1].isdigit():
        return int(p[0]), int(p[1])
    if len(p) == 1 and p[0].isdigit() and len(p[0]) == 4:
        return int(p[0]), None
    return None


def _fmt_periodo(p) -> str:
    return f"{p[0]}-{p[1]:02d}" if p[1] else str(p[0])


def _faltando(pers: set, granularidade: str) -> list:
    """Periodos entre o primeiro e o ultimo coletados que nao tem unidade nenhuma."""
    if granularidade == "mes":
        meses = sorted(p for p in pers if p[1])
        if len(meses) < 2:
            return []
        (a0, m0), (a1, m1) = meses[0], meses[-1]
        esperados = {(a, m) for a in range(a0, a1 + 1) for m in range(1, 13)
                     if (a0, m0) <= (a, m) <= (a1, m1)}
        return sorted(esperados - set(meses))
    if granularidade == "ano":
        anos = sorted(p[0] for p in pers)
        if len(anos) < 2:
            return []
        return [(a, None) for a in range(anos[0], anos[-1] + 1) if a not in anos]
    return []


_COLS_REL = ["Dado", "Órgão", "Período", "Com dados", "Sem dados na fonte", "Falharam", "Pendentes",
             "Meses faltando", "Tamanho", "Atualizado"]


def _bytes_legivel(n: int) -> str:
    n = n or 0
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{n / 1e3:.1f} KB" if n >= 1e3 else f"{n} B"


def _linha_rel(r: dict) -> list:
    return [r["nome"], r["orgao"], r["de"] + (f" a {r['ate']}" if r["ate"] and r["ate"] != r["de"] else ""),
            r["com_dados"], r["sem_dados"], r["falharam"], r["pendentes"], r["lacunas_n"],
            _bytes_legivel(r["bytes"]), (r["atualizado"] or "")[:16].replace("T", " ")]


def _filtros_texto(dataset, orgao, ano, situacao) -> str:
    partes = []
    if dataset:
        partes.append(f"dado: {_DATASET_PT.get(dataset) or dataset}")
    if orgao:
        partes.append(f"órgão contém '{orgao}'")
    if ano:
        partes.append(f"ano: {ano}")
    if situacao:
        partes.append(f"situação: {situacao}")
    return "; ".join(partes) or "sem filtros (tudo)"


def _rel_xlsx(saida: list, resumo: dict, filtros: str) -> bytes:
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Relatório"
    ws.append(_COLS_REL + ["Períodos com falha", "Períodos faltando"])
    for r in saida:
        ws.append(_linha_rel(r) + [" ".join(r["periodos_com_falha"]),
                                   " ".join(r["lacunas"]) + (" ..." if r["lacunas_n"] > len(r["lacunas"]) else "")])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F4E79")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    vermelho, amarelo = PatternFill("solid", fgColor="F8D7DA"), PatternFill("solid", fgColor="FFF3CD")
    for row in ws.iter_rows(min_row=2):
        if row[5].value:
            row[5].fill = vermelho
        if row[7].value:
            row[7].fill = amarelo
    for i, larg in enumerate([34, 26, 20, 11, 14, 10, 10, 13, 12, 17, 34, 34], start=1):
        ws.column_dimensions[get_column_letter(i)].width = larg
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    res = wb.create_sheet("Resumo")
    res.append(["Relatório de coletas", ""])
    res.append(["Filtros", filtros])
    for k, v in (("Linhas", resumo["linhas"]), ("Unidades de coleta", resumo["unidades"]),
                 ("Com dados", resumo["com_dados"]), ("Sem dados na fonte", resumo["sem_dados"]),
                 ("Falharam", resumo["falharam"]), ("Pendentes", resumo["pendentes"]),
                 ("Com meses faltando", resumo["com_lacunas"]), ("Tamanho", _bytes_legivel(resumo["bytes"]))):
        res.append([k, v])
    res["A1"].font = Font(bold=True, size=14)
    res.column_dimensions["A"].width = 26
    res.column_dimensions["B"].width = 60
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _dados_narrativa(s, dataset, orgao, ano) -> dict:
    """Dados extras do PDF 'o que aconteceu na coleta': janela de tempo, falhas por
    motivo (com os periodos) e sem dados por tipo. Respeita os filtros."""
    docs = s.execute(
        select(Documento.url_origem, Documento.status_download, Documento.erro, Documento.downloaded_at)
        .where(Documento.url_origem.like("transparencia://%"))
    ).all()
    primeiro = ultimo = None
    falhas_por: dict = {}
    sem_dados_por: dict = {}
    for url, st, erro, quando in docs:
        ds = url.split("://", 1)[-1].split("/")[0]
        chave, org = _parse_unidade(url)
        per = _periodo(chave)
        if dataset and ds != dataset:
            continue
        if orgao and orgao.lower() not in (org or "(todos)").lower():
            continue
        if ano and not (per and per[0] == ano):
            continue
        if quando:
            primeiro = quando if primeiro is None or quando < primeiro else primeiro
            ultimo = quando if ultimo is None or quando > ultimo else ultimo
        rotulo_per = _fmt_periodo(per) if per else (chave or "")
        if st.value == "FAILED":
            motivo = " ".join((erro or "sem motivo registrado").split())[:150]
            g = falhas_por.setdefault((ds, motivo), {"n": 0, "orgaos": set(), "pers": set()})
        elif st.value == "SEM_DADOS":
            g = sem_dados_por.setdefault(ds, {"n": 0, "orgaos": set(), "pers": set()})
        else:
            continue
        g["n"] += 1
        g["orgaos"].add(org or "(todos)")
        g["pers"].add(rotulo_per)
    return {"primeiro": primeiro, "ultimo": ultimo, "falhas_por": falhas_por, "sem_dados_por": sem_dados_por}


def _rel_pdf(saida: list, resumo: dict, filtros: str, extra: dict | None = None) -> bytes:
    """PDF explicativo, em texto (sem tabelas): o que temos, o que nao temos e o motivo.
    A tabela completa, uma linha por dado e orgao, fica no Excel e no CSV."""
    import io
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import CondPageBreak, Paragraph, SimpleDocTemplate, Spacer

    extra = extra or {"primeiro": None, "ultimo": None, "falhas_por": {}, "sem_dados_por": {}}
    belem = timezone(timedelta(hours=-3))

    def dia(d):
        return d.astimezone(belem).strftime("%d/%m/%Y") if d else "-"

    def num(x):
        return f"{x:,}".replace(",", ".")

    def nome_ds(ds):
        return _DATASET_PT.get(ds) or ds.replace("_", " ")

    def motivo_claro(m):
        m = m.replace("Falhou depois de várias tentativas: ", "")
        if "Connection timed out" in m or "WebSocketTimeout" in m:
            return "a conexão com o site expirou (" + m + ")"
        return m

    base = ParagraphStyle("b", fontName="Helvetica", fontSize=10.5, leading=15)
    h2 = ParagraphStyle("h", parent=base, fontName="Helvetica-Bold", fontSize=13, leading=17,
                        textColor=colors.HexColor("#1f4e79"), spaceBefore=12, spaceAfter=4)
    item = ParagraphStyle("l", parent=base, leftIndent=12, bulletIndent=2, spaceAfter=3)
    cinza = ParagraphStyle("g", parent=base, fontSize=9, textColor=colors.grey)

    def p(t, estilo=base):
        return Paragraph(t, estilo)

    def li(t):
        return Paragraph(t, item, bulletText="•")

    def secao(titulo):
        return [CondPageBreak(40 * mm), Paragraph(titulo, h2)]

    total = resumo["unidades"] or 0
    pct = (resumo["com_dados"] * 100 // total) if total else 0
    por_ds: dict = {}
    for r in saida:
        if r["com_dados"]:
            por_ds.setdefault(r["nome"], set()).add(r["orgao"])

    c = [
        p("<b>Relatório da coleta</b>", ParagraphStyle("t", parent=base, fontSize=18, leading=22)),
        p(f"O que temos, o que não temos e o motivo · gerado em "
          f"{datetime.now(belem).strftime('%d/%m/%Y %H:%M')} · filtros: {escape(filtros)}", cinza),
    ]

    # 1. o que temos
    janela = (f"Entre {dia(extra['primeiro'])} e {dia(extra['ultimo'])} o sistema tentou "
              if extra["primeiro"] else "O sistema tentou ")
    c += secao("1. O que temos")
    c.append(p(
        f"{janela}<b>{num(total)}</b> coletas (cada uma é um mês, um ano ou uma fotografia de um dado de um órgão). "
        f"<b>{num(resumo['com_dados'])}</b> ({pct}%) trouxeram dados, num total de "
        f"<b>{_bytes_legivel(resumo['bytes'])}</b>."))
    if por_ds:
        maiores = sorted(por_ds.items(), key=lambda kv: -len(kv[1]))[:6]
        destaque = ", ".join(f"{escape(n)} ({len(o)} órgãos ou entidades)" for n, o in maiores)
        c.append(Spacer(1, 4))
        c.append(p(f"São <b>{len(por_ds)}</b> tipos de dado diferentes. Os que cobrem mais órgãos: {destaque}. "
                   "A lista completa, por órgão, está no Excel."))

    # 2. o que nao temos e o motivo
    c += secao("2. O que não temos, e o motivo")
    c.append(p("<b>Falhas — o sistema tentou e não conseguiu.</b> É o que precisa de ação:"))
    if extra["falhas_por"]:
        for (ds, motivo), g in sorted(extra["falhas_por"].items(), key=lambda kv: -kv[1]["n"]):
            pers = sorted(g["pers"])
            faixa = pers[0] if len(pers) == 1 else f"{pers[0]} a {pers[-1]}"
            c.append(li(f"<b>{escape(nome_ds(ds))}</b> ({escape(', '.join(sorted(g['orgaos'])))}): "
                        f"{g['n']} período(s), {escape(faixa)}. Motivo: {escape(motivo_claro(motivo))}."))
    else:
        c.append(li("Nenhuma falha neste momento."))
    c.append(Spacer(1, 4))
    c.append(p(f"<b>Sem dados na fonte — o portal respondeu, mas não publica.</b> "
               f"São <b>{num(resumo['sem_dados'])}</b> coletas vazias. Não é falha do sistema; é o que a fonte não tem:"))
    sd = sorted(extra["sem_dados_por"].items(), key=lambda kv: -kv[1]["n"])
    for ds, g in sd[:8]:
        c.append(li(f"<b>{escape(nome_ds(ds))}</b>: {num(g['n'])} período(s) sem dados, em {len(g['orgaos'])} órgão(s)."))
    if len(sd) > 8:
        c.append(p(f"E mais {len(sd) - 8} tipo(s) de dado com poucas ocorrências."))
    com_lac = sum(1 for r in saida if r["lacunas_n"])
    if com_lac:
        c.append(Spacer(1, 4))
        c.append(p(f"<b>Períodos que o sistema não tentou.</b> Em {com_lac} combinações de dado e órgão há meses ou anos entre "
                   "o primeiro e o último coletados que nunca foram pedidos. Pode ser lacuna real ou só o jeito como aquele "
                   "dado é coletado."))
    c.append(Spacer(1, 4))
    c.append(p("<b>Fora do alcance.</b>"))
    c.append(li("TCE-PA: o portal exige verificação anti-robô (CAPTCHA) e não pode ser coletado automaticamente."))
    c.append(Spacer(1, 8))
    c.append(p("A tabela completa, uma linha por dado e órgão, com os períodos de cada falha e de cada lacuna, "
               "está no Excel e no CSV do relatório. Este relatório mostra o estado no momento em que foi gerado.", cinza))

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm, topMargin=18 * mm,
                      bottomMargin=18 * mm, title="Relatório da coleta").build(c)
    return buf.getvalue()


# ---- PDF "por orgao": matriz de quem tem o que (montada a partir do que foi coletado) ----
_COLS_ORGAO = ["Folha", "Empenhos", "Despesas", "Pagamentos", "Receitas", "Diárias", "Licitações", "Contratos",
               "Convênios", "Pessoal e estrutura", "Planejamento", "Outros"]
_DS_COLUNA = {
    "Folha": ("folha", "tjpa_folha", "dpepa_folha", "alepa_folha", "tcm_folha", "mppa_folha"),
    "Empenhos": ("empenhos", "tjpa_empenhos", "tcm_empenhos", "mppa_empenhos", "empenhos_ug"),
    "Despesas": ("despesas", "despesas_ug", "dpepa_despesas", "alepa_despesas", "tcm_despesas", "mppa_despesas"),
    "Pagamentos": ("alepa_pagamentos", "tcm_pagamentos", "mppa_pagamentos"),
    "Receitas": ("receitas", "dpepa_receitas", "alepa_receitas", "tcm_receitas", "mppa_receitas"),
    "Diárias": ("diarias", "alepa_diarias", "alepa_diarias_deputados", "tcm_diarias", "mppa_diarias"),
    "Licitações": ("licitacoes", "tjpa_licitacoes", "dpepa_licitacoes", "alepa_licitacoes"),
    "Contratos": ("pncp_contratos", "dpepa_contratos", "alepa_contratos"),
    "Convênios": ("transf_voluntarias", "dpepa_convenios", "sigplan_convenios_entidades",
                  "sigplan_convenios_pref_obras", "sigplan_convenios_pref_obras_sf", "sigplan_convenios_prefeituras"),
    "Pessoal e estrutura": ("alepa_quadro_pessoal", "alepa_estagiarios", "alepa_terceirizados"),
    "Planejamento": ("sigplan_acoes", "sigplan_programas_ano", "sigplan_programas_ppa", "sigplan_invest_equipamentos",
                     "sigplan_invest_obras", "sigplan_invest_obras_sf"),
}
_COLUNA_DE = {ds: col for col, dss in _DS_COLUNA.items() for ds in dss}  # o resto cai em "Outros"
_GRUPOS_PODER = (  # (prefixo do dado, nome da linha)
    ("tjpa_", "TJPA — Tribunal de Justiça (inclui FRJ e FRC nos empenhos)"),
    ("dpepa_", "DPE-PA — Defensoria Pública"),
    ("alepa_", "ALEPA e entidades (PSSP-ALEPA, FRTPA, FELEPA, IGEPPS ALEPA)"),
    ("tcm_", "TCM-PA — Tribunal de Contas dos Municípios"),
    ("mppa_", "MPPA — Ministério Público"),
    ("sigplan_", "ESTADO-PA — SIGPLAN (abrangência estadual)"),
)
_NOTAS_FIXAS = {
    "tjpa_": "Folha só em out/nov/dez de cada ano (é o que o tribunal publica).",
    "sigplan_": "Ações, programas, obras e investimentos; convênios com entidades e prefeituras.",
}


def _nz(s: str) -> str:
    import re
    import unicodedata

    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().upper()
    s = re.sub(r"[^A-Z0-9]", "", s)
    return s[:-2] if s.endswith("PA") and len(s) > 4 else s


def _rel_pdf_orgaos(saida: list) -> bytes:
    """Matriz 'quem tem o que': Executivo (uma linha por orgao), outros poderes e fundos.
    Tudo sai do que foi coletado; as observacoes de falha vem da contagem do sistema."""
    import io
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    def eh_poder(ds):
        return any(ds.startswith(p) for p, _ in _GRUPOS_PODER)

    base = ParagraphStyle("b", fontName="Helvetica", fontSize=9, leading=12)
    peq = ParagraphStyle("p", parent=base, fontSize=8, leading=10.5)
    cel = ParagraphStyle("c", parent=base, fontSize=8.5, leading=10.5)
    cab = ParagraphStyle("h", parent=base, fontName="Helvetica-Bold", fontSize=7, leading=8.5,
                         textColor=colors.white, alignment=1)
    azul = colors.HexColor("#1f4e79")
    h2 = ParagraphStyle("h2", parent=base, fontName="Helvetica-Bold", fontSize=11.5, leading=15, textColor=azul,
                        spaceBefore=8, spaceAfter=3)
    fundo = {"sim": colors.HexColor("#d4edda"), "–": colors.HexColor("#f2f2f2"), "?": colors.HexColor("#fff3cd"),
             "geral": colors.HexColor("#dbe9f6")}
    rotulo = {"sim": "<font name='Helvetica-Bold' color='#1e6b2f'>sim</font>", "–": "<font color='#9a9a9a'>-</font>",
              "?": "<font name='Helvetica-Bold' color='#8a6d00'>?</font>", "geral": "<font color='#1f4e79'>geral</font>"}

    tem: dict = {}      # dataset -> orgaos (normalizados) com dados
    ds_com_dados = set()
    falhas = []
    for r in saida:
        if r["com_dados"]:
            tem.setdefault(r["dataset"], set()).add(_nz(r["orgao"]))
            ds_com_dados.add(r["dataset"])
        if r["falharam"]:
            falhas.append(r)
    folha_orgaos = sorted({r["orgao"] for r in saida if r["dataset"] == "folha" and r["com_dados"]})

    def estilo_base():
        return [("BACKGROUND", (0, 0), (-1, 0), azul), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#bfbfbf")), ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3), ("LEFTPADDING", (0, 0), (-1, -1), 2),
                ("RIGHTPADDING", (0, 0), (-1, -1), 2), ("LEFTPADDING", (0, 1), (0, -1), 5)]

    def tabela(linhas):  # linhas: [(nome, obs, {coluna: valor})]
        dados = [[Paragraph("Órgão", ParagraphStyle("o", parent=cab, alignment=0))]
                 + [Paragraph(c, cab) for c in _COLS_ORGAO]]
        estilo = estilo_base()
        for i, (nome, obs, vals) in enumerate(linhas, start=1):
            txt = f"<b>{escape(nome)}</b>" + (f"<br/><font size=7 color='#555555'>{escape(obs)}</font>" if obs else "")
            linha = [Paragraph(txt, cel)]
            for j, c in enumerate(_COLS_ORGAO, start=1):
                v = vals.get(c, "–")
                estilo.append(("BACKGROUND", (j, i), (j, i), fundo[v]))
                linha.append(Paragraph(rotulo[v], ParagraphStyle("x", parent=cel, alignment=1)))
            dados.append(linha)
        t = Table(dados, repeatRows=1, colWidths=[63 * mm] + [17.4 * mm] * len(_COLS_ORGAO))
        t.setStyle(TableStyle(estilo))
        return t

    def com_dados_no_grupo(datasets):
        out: dict = {}
        for ds in datasets:
            if ds in ds_com_dados:
                out[_COLUNA_DE.get(ds, "Outros")] = "sim"
        return out

    # 1. Executivo: uma linha por orgao
    exec_ds = {ds for ds in ds_com_dados if not eh_poder(ds) and ds not in ("empenhos_ug", "despesas_ug")}
    geral = {_COLUNA_DE.get(ds, "Outros") for ds in exec_ds}
    por_sigla = {"Empenhos": "empenhos", "Despesas": "despesas", "Licitações": "licitacoes",
                 "Contratos": "pncp_contratos", "Convênios": "transf_voluntarias"}
    linhas_exec = []
    for o in folha_orgaos:
        vals, duvida = {"Folha": "sim"}, []
        for col, ds in por_sigla.items():
            if _nz(o) in tem.get(ds, set()):
                vals[col] = "sim"
            elif col in ("Empenhos", "Despesas"):
                vals[col] = "?"
                duvida.append(col.lower())
        for col in geral - {"Folha"} - set(por_sigla):
            vals[col] = "geral"
        obs = "Empenhos e despesas: o portal usa outro nome para este órgão; não foi possível confirmar." if duvida else ""
        linhas_exec.append((o, obs, vals))

    # 2. outros poderes: uma linha por grupo
    linhas_poder = []
    for prefixo, nome in _GRUPOS_PODER:
        dss = [ds for ds in ds_com_dados if ds.startswith(prefixo)]
        if not dss and not any(r["dataset"].startswith(prefixo) for r in saida):
            continue
        vals = com_dados_no_grupo(dss)
        notas = [_NOTAS_FIXAS[prefixo]] if prefixo in _NOTAS_FIXAS else []
        n_f = sum(r["falharam"] for r in saida if r["dataset"].startswith(prefixo))
        if n_f:
            notas.append(f"{n_f} coleta(s) com falha (veja o item 4).")
        linhas_poder.append((nome, " ".join(notas), vals))

    # 3. fundos e encargos (unidades gestoras)
    fundos = sorted({r["orgao"] for r in saida if r["dataset"] in ("empenhos_ug", "despesas_ug") and r["com_dados"]},
                    key=str.upper)
    vistos, nomes_fundos = set(), []
    for f in fundos:
        if _nz(f) not in vistos:
            vistos.add(_nz(f))
            nomes_fundos.append(f)
    linhas_fundos = []
    if nomes_fundos:
        linhas_fundos.append(("Fundos e encargos (unidades gestoras dentro de órgãos maiores)",
                              ", ".join(nomes_fundos) + ".", com_dados_no_grupo(["empenhos_ug", "despesas_ug"])))

    # 4. o que nao foi possivel coletar
    itens = [f"<b>{escape(r['nome'])}</b> ({escape(r['orgao'])}): {r['falharam']} período(s) com falha"
             + (f" — {escape(', '.join(r['periodos_com_falha'][:6]))}" if r["periodos_com_falha"] else "") + "."
             for r in sorted(falhas, key=lambda r: -r["falharam"])]
    itens += ["<b>TCE-PA — Tribunal de Contas do Estado:</b> o portal exige CAPTCHA (verificação anti-robô) e não pode ser coletado automaticamente."]

    from datetime import datetime as _dt

    def secao(titulo, conteudo, junto=False):
        bloco = [Paragraph(titulo, h2), conteudo]
        return [KeepTogether(bloco)] if junto else bloco

    corpo = [
        Paragraph("<b>Dados coletados por órgão — Pará</b>", ParagraphStyle("t", parent=base, fontSize=17, leading=21, textColor=azul)),
        Paragraph(f"Portal da Transparência do Estado e portais próprios dos outros poderes · posição em {_dt.now().strftime('%d/%m/%Y')}",
                  ParagraphStyle("s", parent=base, fontSize=10, leading=13, textColor=colors.HexColor("#444444"))),
        Spacer(1, 6),
        Paragraph("<b>Como ler:</b> <b>sim</b> = coletado, até onde cada portal publica; <b>-</b> = não coletado ou o portal não publica; "
                  "<b>?</b> = o portal usa outro nome para esse órgão nesse dado e o sistema não conseguiu confirmar sozinho; "
                  "<b>geral</b> = coletado para o Executivo como um todo, sem divisão por órgão.", base),
        Spacer(1, 4),
    ]
    corpo += secao(f"1. Poder Executivo — {len(linhas_exec)} órgãos, autarquias, fundações e empresas", tabela(linhas_exec)) \
        if linhas_exec else []
    if linhas_poder:
        corpo += secao("2. Outros poderes e órgãos autônomos", tabela(linhas_poder), junto=True)
    if linhas_fundos:
        corpo += secao("3. Fundos e encargos", tabela(linhas_fundos), junto=True)
    corpo += secao("4. Itens que não foi possível coletar",
                   Paragraph("<br/>".join("• " + i for i in itens), base), junto=True)
    corpo += [Spacer(1, 8), Paragraph(
        "<b>Observações.</b> Cada portal publica o que quer: nem todo órgão tem todos os tipos de dado. Os nomes são as siglas "
        "usadas pelo sistema; os nomes por extenso e os períodos de cada falha estão no Excel do relatório.", peq)]

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm,
                      bottomMargin=12 * mm, title="Dados coletados por órgão").build(corpo)
    return buf.getvalue()


@router.get("/relatorio/cobertura")
def relatorio_cobertura(
    dataset: Optional[str] = None,
    orgao: Optional[str] = None,
    ano: Optional[int] = None,
    situacao: Optional[str] = None,
    formato: str = "json",
    s: Session = Depends(get_session),
):
    """Relatorio de tudo o que foi coletado dos dados abertos e do que nao foi.

    Uma linha por (tipo de dado x orgao) com as unidades de coleta por situacao:
    com dados, sem dados na fonte, com falha, pendentes, e as lacunas (meses/anos
    sem unidade entre o primeiro e o ultimo coletados).
    formato: json | csv | xlsx | pdf (texto) | pdf_orgaos (matriz por orgao).
    situacao: SUCCESS | SEM_DADOS | FAILED | PENDING | lacunas | problema
    ('problema' = falhou, pendente ou com lacuna)."""
    linhas = s.execute(
        select(Documento.url_origem, Documento.status_download, Documento.tamanho_bytes,
               Documento.downloaded_at).where(Documento.url_origem.like("transparencia://%"))
    ).all()
    datasets_vistos, anos_vistos, grupos = set(), set(), {}
    for url, st, tam, quando in linhas:
        ds = url.split("://", 1)[-1].split("/")[0]
        chave, org = _parse_unidade(url)
        per = _periodo(chave)
        datasets_vistos.add(ds)
        if per:
            anos_vistos.add(per[0])
        if dataset and ds != dataset:
            continue
        if orgao and orgao.lower() not in (org or "(todos)").lower():
            continue
        if ano and not (per and per[0] == ano):
            continue
        g = grupos.setdefault((ds, org or "(todos)"), {
            "n": dict.fromkeys(_SITUACOES_REL, 0), "pers": set(), "falhas": set(),
            "bytes": 0, "quando": None,
        })
        g["n"][st.value] = g["n"].get(st.value, 0) + 1
        if per:
            g["pers"].add(per)
            if st.value == "FAILED":
                g["falhas"].add(per)
        g["bytes"] += tam or 0
        if quando and (g["quando"] is None or quando > g["quando"]):
            g["quando"] = quando

    saida = []
    for (ds, org), g in sorted(grupos.items(), key=lambda kv: (_DATASET_PT.get(kv[0][0], kv[0][0]), kv[0][1])):
        spec = transparencia.get_spec(ds)
        falt = _faltando(g["pers"], getattr(spec, "granularity", ""))
        n = g["n"]
        if situacao in _SITUACOES_REL and not n.get(situacao):
            continue
        if situacao == "lacunas" and not falt:
            continue
        if situacao == "problema" and not (n["FAILED"] or n["PENDING"] or falt):
            continue
        pers = sorted(g["pers"])
        saida.append({
            "dataset": ds,
            "nome": _DATASET_PT.get(ds) or ds.replace("_", " "),
            "orgao": org,
            "total": sum(n.values()),
            "com_dados": n["SUCCESS"], "sem_dados": n["SEM_DADOS"],
            "falharam": n["FAILED"], "pendentes": n["PENDING"],
            "de": _fmt_periodo(pers[0]) if pers else "", "ate": _fmt_periodo(pers[-1]) if pers else "",
            "periodos_com_falha": [_fmt_periodo(p) for p in sorted(g["falhas"])][:24],
            "lacunas": [_fmt_periodo(p) for p in falt][:24], "lacunas_n": len(falt),
            "bytes": g["bytes"],
            "atualizado": g["quando"].isoformat() if g["quando"] else None,
        })

    if formato in ("xlsx", "pdf", "pdf_orgaos"):
        resumo_ = {
            "linhas": len(saida), "unidades": sum(r["total"] for r in saida),
            "com_dados": sum(r["com_dados"] for r in saida), "sem_dados": sum(r["sem_dados"] for r in saida),
            "falharam": sum(r["falharam"] for r in saida), "pendentes": sum(r["pendentes"] for r in saida),
            "com_lacunas": sum(1 for r in saida if r["lacunas_n"]), "bytes": sum(r["bytes"] for r in saida),
        }
        try:
            if formato == "pdf_orgaos":
                conteudo = _rel_pdf_orgaos(saida)
            elif formato == "pdf":
                conteudo = _rel_pdf(saida, resumo_, _filtros_texto(dataset, orgao, ano, situacao),
                                    _dados_narrativa(s, dataset, orgao, ano))
            else:
                conteudo = _rel_xlsx(saida, resumo_, _filtros_texto(dataset, orgao, ano, situacao))
        except ImportError:
            raise HTTPException(503, f"Exportar em {formato} precisa de uma biblioteca que este servidor ainda não tem (atualizar o sistema)")
        tipo = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if formato == "xlsx"
                else "application/pdf")
        arquivo = "dados-coletados-por-orgao.pdf" if formato == "pdf_orgaos" else f"relatorio-coletas.{formato}"
        return Response(content=conteudo, media_type=tipo,
                        headers={"Content-Disposition": f'attachment; filename="{arquivo}"'})

    if formato == "csv":
        import csv
        import io

        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["dado", "orgao", "unidades", "com_dados", "sem_dados_na_fonte", "falharam", "pendentes",
                    "de", "ate", "periodos_com_falha", "periodos_faltando", "bytes", "atualizado"])
        for r in saida:
            w.writerow([celula_segura(v) for v in (
                r["nome"], r["orgao"], r["total"], r["com_dados"], r["sem_dados"], r["falharam"],
                r["pendentes"], r["de"], r["ate"], " ".join(r["periodos_com_falha"]),
                " ".join(r["lacunas"]) + (" ..." if r["lacunas_n"] > len(r["lacunas"]) else ""),
                r["bytes"], r["atualizado"] or "")])
        return Response(
            content=("\ufeff" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="relatorio-coletas.csv"'},
        )

    return {
        "resumo": {
            "linhas": len(saida),
            "unidades": sum(r["total"] for r in saida),
            "com_dados": sum(r["com_dados"] for r in saida),
            "sem_dados": sum(r["sem_dados"] for r in saida),
            "falharam": sum(r["falharam"] for r in saida),
            "pendentes": sum(r["pendentes"] for r in saida),
            "com_lacunas": sum(1 for r in saida if r["lacunas_n"]),
            "bytes": sum(r["bytes"] for r in saida),
        },
        "filtros": {
            "datasets": sorted(
                ({"slug": d, "nome": _DATASET_PT.get(d) or d.replace("_", " ")} for d in datasets_vistos),
                key=lambda x: x["nome"],
            ),
            "anos": sorted(anos_vistos, reverse=True),
        },
        "linhas": saida,
    }
