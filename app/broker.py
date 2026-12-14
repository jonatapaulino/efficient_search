import json
import logging

import pika

from app import config

log = logging.getLogger(__name__)


def _connect() -> pika.BlockingConnection:
    params = pika.ConnectionParameters(
        host=config.RABBITMQ_HOST,
        port=config.RABBITMQ_PORT,
        virtual_host=config.RABBITMQ_VHOST,
        credentials=pika.PlainCredentials(config.RABBITMQ_USER, config.RABBITMQ_PASS),
        heartbeat=120,
        blocked_connection_timeout=60,
    )
    return pika.BlockingConnection(params)


def declare_topology(channel) -> None:
    """DLX fanout + fila cemiterio. As filas do Celery sao declaradas pelo kombu."""
    channel.exchange_declare(exchange=config.DLX_EXCHANGE, exchange_type="fanout", durable=True)
    channel.queue_declare(queue=config.Q_DEAD, durable=True)
    channel.queue_bind(queue=config.Q_DEAD, exchange=config.DLX_EXCHANGE)


def send_to_dead(payload: dict, reason: str) -> bool:
    """Publica uma tarefa morta na DLX (apos esgotar os retries do Celery).

    Retorna False se o broker estiver indisponivel ou nao confirmar a
    gravacao — o chamador deve persistir o dead letter localmente para nao
    perder o rastro."""
    conn = None
    try:
        conn = _connect()
        ch = conn.channel()
        ch.confirm_delivery()  # basic_publish so volta depois que o broker gravou
        declare_topology(ch)
        ch.basic_publish(
            exchange=config.DLX_EXCHANGE,
            routing_key="",
            body=json.dumps({"payload": payload, "reason": reason}, default=str).encode(),
            properties=pika.BasicProperties(
                delivery_mode=pika.DeliveryMode.Persistent,
                content_type="application/json",
            ),
            mandatory=True,
        )
        return True
    except (pika.exceptions.AMQPError, OSError):
        # OSError: DNS/socket (ex.: container do rabbitmq parado -> gaierror).
        # Sem isso o on_failure quebrava antes de fechar o documento/job.
        log.exception("Falha ao publicar na DLX")
        return False
    finally:
        if conn is not None and conn.is_open:
            try:
                conn.close()
            except (pika.exceptions.AMQPError, OSError):
                pass


def queue_depths() -> dict:
    """Mensagens esperando em cada fila (-1 = nao consegui consultar)."""
    depths = {config.Q_DISCOVERY: -1, config.Q_DOWNLOAD: -1, config.Q_DEAD: -1}
    try:
        conn = _connect()
        ch = conn.channel()
        for q in depths:
            try:
                ok = ch.queue_declare(queue=q, passive=True)
                depths[q] = ok.method.message_count
            except pika.exceptions.ChannelClosedByBroker:
                ch = conn.channel()
        conn.close()
    except (pika.exceptions.AMQPError, OSError):
        log.exception("Falha ao consultar profundidade das filas")
    return depths
