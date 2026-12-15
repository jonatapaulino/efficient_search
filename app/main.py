import logging
import mimetypes
from contextlib import asynccontextmanager
from pathlib import Path

import pika
from fastapi import FastAPI
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi_pagination import add_pagination
from sqlalchemy import text

from app import broker, config, json_logging, storage
from app.database import SessionLocal, engine, init_db
from app.models import Secretaria
from app.routers import router
from app.seguranca import ProtecaoDeOrigem

json_logging.setup()
log = logging.getLogger(__name__)


def seed_secretarias() -> None:
    """Semeia secretarias a partir de SEED_SECRETARIAS (SIGLA=url;SIGLA2=url2)."""
    pairs = [p.strip() for p in config.SEED_SECRETARIAS.split(";") if "=" in p]
    if not pairs:
        return
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    with SessionLocal() as s:
        for pair in pairs:
            sigla, _, url = pair.partition("=")
            s.execute(
                pg_insert(Secretaria)
                .values(sigla=sigla.strip().upper(), url_base=url.strip())
                .on_conflict_do_nothing(index_elements=["sigla"])
            )
        s.commit()
        log.info("Seed: %d secretarias registradas", len(pairs))


def seed_fontes_virtuais() -> None:
    """Fontes que nao sao portais de crawl (tipo 'api'): aparecem na tela inicial
    e disparam um dataset. IOEPA = Diario Oficial do Estado."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    with SessionLocal() as s:
        s.execute(
            pg_insert(Secretaria)
            .values(
                sigla="IOEPA", url_base="https://www.ioepa.com.br/pages/",
                tipo="api", is_ativa=True,
            )
            .on_conflict_do_nothing(index_elements=["sigla"])
        )
        s.commit()


def avisos_de_credenciais(env=None) -> list[str]:
    """Senhas padrao ('scraper') e Flower sem senha — o sistema funciona, mas
    qualquer processo/pessoa com acesso as portas entra. Vai para o log na subida."""
    import os

    env = os.environ if env is None else env
    avisos = [
        f"{nome} esta com o valor padrao 'scraper' — troque no .env ({dica})"
        for nome, dica in (
            ("RABBITMQ_PASS", "e no RabbitMQ: rabbitmqctl change_password"),
            ("POSTGRES_PASSWORD", "e no banco: ALTER USER ... PASSWORD"),
            ("BROWSERLESS_TOKEN", "basta reiniciar"),
        )
        if (env.get(nome) or "scraper") == "scraper"
    ]
    if not (env.get("FLOWER_BASIC_AUTH") or "").strip():
        avisos.append("Flower (monitor das filas) sem senha — defina FLOWER_BASIC_AUTH=usuario:senha no .env")
    return avisos


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    seed_secretarias()
    seed_fontes_virtuais()
    for aviso in avisos_de_credenciais():
        log.warning("Seguranca: %s", aviso)
    try:
        conn = broker._connect()
        broker.declare_topology(conn.channel())
        conn.close()
    except (pika.exceptions.AMQPError, OSError):  # OSError: nome do rabbitmq nao resolve
        log.warning("RabbitMQ indisponivel no startup — DLX sera declarada sob demanda")
    yield


app = FastAPI(title="Coletor de Dados Públicos", version=config.APP_VERSION, lifespan=lifespan)
app.include_router(router)
add_pagination(app)


@app.get("/health")
def health():
    """Health profundo: verifica cada dependencia com timeout curto."""
    deps = {}
    try:
        with engine.connect() as c:
            c.execute(text("SELECT 1"))
        deps["postgres"] = "ok"
    except Exception:
        deps["postgres"] = "down"
    try:
        broker._connect().close()
        deps["rabbitmq"] = "ok"
    except Exception:
        deps["rabbitmq"] = "down"
    # pasta de downloads (unica copia dos arquivos) montada e com escrita
    deps["arquivos"] = "ok" if storage.pronto() else "down"
    healthy = all(v == "ok" for v in deps.values())
    return JSONResponse(
        {"status": "ok" if healthy else "degraded", "versao": config.APP_VERSION, "deps": deps},
        status_code=200 if healthy else 503,
    )


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/ui/")


@app.middleware("http")
async def _ui_sem_cache(request, call_next):
    """Painel sempre revalida: o navegador nao fica com app.js/style.css antigos."""
    resp = await call_next(request)
    if request.url.path.startswith("/ui"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


# por ultimo = a camada mais externa: recusa pedidos de outros sites antes de tudo
app.add_middleware(ProtecaoDeOrigem)


# a imagem enxuta nao conhece .woff2: sem isto a fonte do painel sai como "application/octet-stream"
mimetypes.add_type("font/woff2", ".woff2")
app.mount("/ui", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="ui")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000)
