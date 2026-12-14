import logging
import os
import tempfile

from celery import Celery
from celery.schedules import crontab
from kombu import Exchange, Queue

from app import config, json_logging

json_logging.setup()
log = logging.getLogger(__name__)

celery = Celery("scraper", broker=config.CELERY_BROKER_URL, include=["app.tasks"])

celery.conf.update(
    task_queues=(
        Queue(
            config.Q_DISCOVERY,
            Exchange(config.EXCHANGE, type="direct"),
            routing_key=config.Q_DISCOVERY,
            durable=True,
            queue_arguments={
                "x-dead-letter-exchange": config.DLX_EXCHANGE,
            },
        ),
        Queue(
            config.Q_DOWNLOAD,
            Exchange(config.EXCHANGE, type="direct"),
            routing_key=config.Q_DOWNLOAD,
            durable=True,
            queue_arguments={
                "x-dead-letter-exchange": config.DLX_EXCHANGE,
            },
        ),
        Queue(
            config.Q_CONTROL,
            Exchange(config.EXCHANGE, type="direct"),
            routing_key=config.Q_CONTROL,
            durable=True,
        ),
    ),
    task_routes={
        "app.tasks.discover_page": {"queue": config.Q_DISCOVERY},
        "app.tasks.download_document": {"queue": config.Q_DOWNLOAD},
        "app.tasks.discover_dataset": {"queue": config.Q_DISCOVERY},
        "app.tasks.fetch_dataset_mes": {"queue": config.Q_DOWNLOAD},
        "app.tasks.coletar_fonte": {"queue": config.Q_DOWNLOAD},
        "app.tasks.enviar_drive": {"queue": config.Q_DOWNLOAD},
        # controle (worker-control, 1 processo: as agendas nunca rodam em paralelo
        # e nao disparam a mesma fonte duas vezes)
        "app.tasks.dispatch_scheduled": {"queue": config.Q_CONTROL},
        "app.tasks.reconcile_stalled": {"queue": config.Q_CONTROL},
        "app.tasks.dispatch_datasets_scheduled": {"queue": config.Q_CONTROL},
        "app.tasks.dispatch_agendadas": {"queue": config.Q_CONTROL},
        "app.tasks.avancar_fila": {"queue": config.Q_CONTROL},
        "app.tasks.avisar_novos": {"queue": config.Q_CONTROL},
        "app.tasks.dispatch_dados_painel": {"queue": config.Q_CONTROL},
    },
    # sem backend de resultados: sem isso o Beat agenda 'celery.backend_cleanup'
    # na fila padrao 'celery', que nenhum worker consome (mensagem fica presa)
    result_expires=None,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    broker_connection_retry_on_startup=True,
    # bem abaixo do consumer_timeout (12 h) do RabbitMQ — ver config.TAREFA_LIMITE_*
    task_soft_time_limit=config.TAREFA_LIMITE_BRANDO_S,
    task_time_limit=config.TAREFA_LIMITE_S,
    # o broker confirma cada publicacao: mensagem que nao entrou na fila vira erro
    # (e a unidade e fechada) em vez de sumir em silencio
    broker_transport_options={"confirm_publish": True},
    # agenda do Beat em /tmp: a pasta da aplicacao (/srv) e do root e o Beat
    # pode rodar sem root (APP_UID); o arquivo nunca esteve num volume (some ao
    # recriar o conteiner), entao mudar o lugar nao muda o comportamento
    beat_schedule_filename=os.path.join(tempfile.gettempdir(), "celerybeat-schedule"),
)


def _cron(expr: str):
    parts = expr.split()
    if len(parts) != 5:
        log.error("Cron invalido: %r", expr)
        return None
    return crontab(
        minute=parts[0], hour=parts[1], day_of_month=parts[2],
        month_of_year=parts[3], day_of_week=parts[4],
    )


def _beat_schedule() -> dict:
    schedule = {}
    dispatch = _cron(config.CELERY_BEAT_CRON)
    if dispatch and config.BEAT_CRAWL_ENABLED:
        schedule["dispatch-active-secretarias"] = {
            "task": "app.tasks.dispatch_scheduled",
            "schedule": dispatch,
        }
    if config.AUTO_DATASETS_ENABLED:
        for nome, expr, grupo in (
            ("auto-diario", config.AUTO_DIARIO_CRON, "diario"),
            ("auto-mensais", config.AUTO_MENSAIS_CRON, "mensais"),
        ):
            c = _cron(expr)
            if c:
                schedule[nome] = {
                    "task": "app.tasks.dispatch_datasets_scheduled",
                    "schedule": c,
                    "args": (grupo,),
                }
    # agendas por fonte (painel): confere a cada 5 min quem ja esta na hora.
    # expires: se o worker de controle ficou fora do ar, as conferencias velhas
    # acumuladas na fila sao descartadas (a proxima ja cobre o atraso)
    schedule["dispatch-agendadas"] = {
        "task": "app.tasks.dispatch_agendadas",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 280},
    }
    # fila automatica de coletas (painel): passa para a proxima quando a atual acaba
    schedule["avancar-fila"] = {
        "task": "app.tasks.avancar_fila",
        "schedule": crontab(minute="*"),
        "options": {"expires": 55},
    }
    # aviso por e-mail dos arquivos novos (so age se ativado no painel)
    schedule["avisar-novos"] = {
        "task": "app.tasks.avisar_novos",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 280},
    }
    # atualizacao automatica dos dados abertos escolhida no painel
    schedule["dados-do-painel"] = {
        "task": "app.tasks.dispatch_dados_painel",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 280},
    }
    reconcile = _cron(config.RECONCILE_CRON)
    if reconcile:
        schedule["reconcile-stalled"] = {
            "task": "app.tasks.reconcile_stalled",
            "schedule": reconcile,
        }
    return schedule


celery.conf.beat_schedule = _beat_schedule()
