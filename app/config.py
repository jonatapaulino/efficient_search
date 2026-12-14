import os

# Versao do sistema: vem da imagem publicada pelo CI (tag vX.Y.Z); 'dev' fora dela
APP_VERSION = os.getenv("APP_VERSION", "dev")
# repositorio de onde sai a versao publicada (aviso de "versao nova" no painel)
GITHUB_REPO = os.getenv("GITHUB_REPO", "jonatapaulino/scraping-para")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


RABBITMQ_HOST = os.getenv("RABBITMQ_HOST", "localhost")
RABBITMQ_PORT = _int("RABBITMQ_PORT", 5672)
RABBITMQ_USER = os.getenv("RABBITMQ_USER", "scraper")
RABBITMQ_PASS = os.getenv("RABBITMQ_PASS", "scraper")
RABBITMQ_VHOST = os.getenv("RABBITMQ_VHOST", "/")

POSTGRES_HOST = os.getenv("POSTGRES_HOST", "localhost")
POSTGRES_PORT = _int("POSTGRES_PORT", 5432)
POSTGRES_DB = os.getenv("POSTGRES_DB", "scraper")
POSTGRES_USER = os.getenv("POSTGRES_USER", "scraper")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD", "scraper")

DATABASE_URL = (
    f"postgresql+psycopg://{POSTGRES_USER}:{POSTGRES_PASSWORD}"
    f"@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"
)
CELERY_BROKER_URL = (
    f"amqp://{RABBITMQ_USER}:{RABBITMQ_PASS}"
    f"@{RABBITMQ_HOST}:{RABBITMQ_PORT}{RABBITMQ_VHOST}"
    if RABBITMQ_VHOST.startswith("/")
    else f"amqp://{RABBITMQ_USER}:{RABBITMQ_PASS}@{RABBITMQ_HOST}:{RABBITMQ_PORT}/{RABBITMQ_VHOST}"
)

MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "localhost:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "raw-docs")
MINIO_SECURE = os.getenv("MINIO_SECURE", "false").lower() == "true"

# Pasta (dentro do container) onde os arquivos baixados ficam — UNICA copia.
# No host ela e a DOWNLOADS_DIR do docker-compose (padrao ./downloads).
# LOCAL_EXPORT_DIR e o nome antigo da mesma configuracao (ainda aceito).
ARQUIVOS_DIR = os.getenv("ARQUIVOS_DIR") or os.getenv("LOCAL_EXPORT_DIR") or "/downloads"
LOCAL_EXPORT_DIR = ARQUIVOS_DIR  # compatibilidade com o codigo/.env antigos
# Segredos (autorizacao do Google Drive, senha do e-mail de aviso): pasta PROPRIA,
# fora da pasta de arquivos — nada que lista, compacta ou envia os arquivos chega
# neles. No docker-compose e o volume 'segredos-data'. Ver app/segredos.py.
SEGREDOS_DIR = os.getenv("SEGREDOS_DIR", "/segredos")
# Envio ao Google Drive (rclone dentro da imagem)
RCLONE_BIN = os.getenv("RCLONE_BIN", "rclone")
RCLONE_CONFIG = os.getenv("RCLONE_CONFIG") or os.path.join(SEGREDOS_DIR, "rclone.conf")
# onde as versoes anteriores guardavam a autorizacao (migrada na primeira leitura)
RCLONE_CONFIG_ANTIGO = os.path.join(ARQUIVOS_DIR, ".drive", "rclone.conf")

# Enderecos (nomes) pelos quais o painel e aberto, alem de localhost e de IPs:
# ex. PAINEL_HOSTS=painel.exemplo.gov.br (publicado por tunel/proxy). Pedidos com
# outro nome sao recusados (protege contra DNS rebinding). '*' desliga a checagem.
PAINEL_HOSTS = [
    h.strip().lower() for h in os.getenv("PAINEL_HOSTS", "").replace(";", ",").split(",") if h.strip()
]

BROWSERLESS_URL = os.getenv("BROWSERLESS_URL", "http://browserless:3000")
BROWSERLESS_TOKEN = os.getenv("BROWSERLESS_TOKEN", "scraper")
# separados por ',' ou ';' (o README sempre documentou ';')
PROXY_POOL = [
    p.strip() for p in os.getenv("PROXY_POOL", "").replace(";", ",").split(",") if p.strip()
]
# A coleta nunca acessa os servicos internos (rabbitmq, postgres, a rede do
# Docker, localhost, metadados da nuvem) — ver app/rede.py. Destinos internos
# que DEVEM ser acessados (ex.: portal na mesma maquina): nomes, IPs ou redes
# CIDR separados por virgula, ex.: 127.0.0.1,10.20.0.0/16,portal.intranet
DESTINOS_PERMITIDOS = os.getenv("DESTINOS_PERMITIDOS", "")

MAX_RETRIES = _int("MAX_RETRIES", 5)
RETRY_BASE_SECONDS = _int("RETRY_BASE_SECONDS", 120)
DISCOVERY_DELAY_SECONDS = _int("DISCOVERY_DELAY_SECONDS", 2)
DOWNLOAD_DELAY_SECONDS = _int("DOWNLOAD_DELAY_SECONDS", 2)
# Whitelist regex p/ PDFs do crawl de portais — só material financeiro/
# contratual (editais, contratos, convenios, atas...); vazio = baixa tudo
CRAWL_PDF_ALLOW = os.getenv(
    "CRAWL_PDF_ALLOW",
    r"edital|contrato|conv.?nio|preg.?o|chamamento|credenciamento|dispensa"
    r"|inexigibilidade|licita|ata.?de.?registro|aditivo|termo.?de"
    r"|ordem.?bancaria|nota.?de.?empenho|empenho|reajuste",
)
DISCOVERY_MAX_DEPTH = _int("DISCOVERY_MAX_DEPTH", 2)
HTTP_TIMEOUT_SECONDS = _int("HTTP_TIMEOUT_SECONDS", 30)
RENDER_FALLBACK = os.getenv("RENDER_FALLBACK", "true").lower() == "true"

CELERY_BEAT_CRON = os.getenv("CELERY_BEAT_CRON", "0 6 * * *")
# Formato: SIGLA=https://url-base;SIGLA2=https://url2
SEED_SECRETARIAS = os.getenv("SEED_SECRETARIAS", "")

# Re-crawl: paginas deduplicadas dentro desta janela (horas) sao puladas;
# passado o prazo, voltam a ser raspadas nas rodadas seguintes
CRAWL_DEDUP_HOURS = _int("CRAWL_DEDUP_HOURS", 20)
# Reconciliador (varredura no Beat): documentos PENDING e jobs RUNNING
# mais velhos que estes limites sao marcados FAILED (orfãos/zumbis)
DOC_ORPHAN_HOURS = _int("DOC_ORPHAN_HOURS", 8)
JOB_STALL_HOURS = _int("JOB_STALL_HOURS", 24)
# ... mas so quando as filas estao vazias (senao o documento pode estar so
# esperando a vez). Acima deste teto, vale mesmo com fila cheia.
ORPHAN_MAX_HOURS = _int("ORPHAN_MAX_HOURS", 72)
RECONCILE_CRON = os.getenv("RECONCILE_CRON", "*/30 * * * *")

# Tempo maximo de uma tarefa. Bem abaixo das 12 h do consumer_timeout do
# RabbitMQ (docker-compose): a mensagem pode esperar no worker por um processo
# livre antes de rodar, e passando do consumer_timeout o RabbitMQ devolvia a
# mensagem a fila e a tarefa recomecava do zero, para sempre. Brando: a tarefa fecha o que faz
# (ou continua numa tarefa nova); rigido: o processo e encerrado.
TAREFA_LIMITE_BRANDO_S = _int("TAREFA_LIMITE_BRANDO_S", 3 * 3600 + 30 * 60)
TAREFA_LIMITE_S = _int("TAREFA_LIMITE_S", 3 * 3600 + 50 * 60)
# Coleta com anexos que passa do limite continua numa tarefa nova (os arquivos
# ja baixados sao pulados) — no maximo este numero de vezes
MAX_CONTINUACOES = _int("MAX_CONTINUACOES", 20)
# Mensagem que derruba o worker (falta de memoria...) volta a fila; depois de
# tantas voltas vai para a fila de erros em vez de travar o worker para sempre
MAX_REENTREGAS = _int("MAX_REENTREGAS", 5)
# Maior arquivo baixado (documentos dos portais e anexos das contratacoes):
# acima disso o download para e conta como falha com o motivo, em vez de
# encher o disco
ARQUIVO_MAX_BYTES = _int("ARQUIVO_MAX_BYTES", 1024 * 1024 * 1024)
# Maior pagina/resposta lida para a memoria (HTML do crawl, API ou tabela da
# coleta, pagina renderizada)
RESPOSTA_MAX_BYTES = _int("RESPOSTA_MAX_BYTES", 100 * 1024 * 1024)
# Coleta de CSV/planilha dentro de .zip: maior arquivo aceito depois de
# descompactado (o CSV e lido em fluxo, sem ir para o disco nem para a memoria;
# o teto so impede que um .zip malicioso ocupe o worker por horas)
DESCOMPACTADO_MAX_BYTES = _int("DESCOMPACTADO_MAX_BYTES", 16 * 1024 * 1024 * 1024)
# Coleta generica com variaveis na URL (um pedido por municipio, por ano...):
# maximo de combinacoes numa fonte
COLETA_MAX_COMBINACOES = _int("COLETA_MAX_COMBINACOES", 2000)
# TLS da coleta (app/tls.py), sempre com o certificado conferido. Os dois
# ajustes abaixo sao os que os navegadores fazem; sem eles varios sites
# oficiais abrem no navegador e falham aqui. "false" desliga.
# - cifras RSA+AES-GCM como ultimo recurso (servidores antigos)
TLS_CIFRAS_ANTIGAS = os.getenv("TLS_CIFRAS_ANTIGAS", "true").strip().lower() not in ("0", "false", "nao", "no", "off")
# - servidor que nao manda o certificado intermediario: busca no endereco que
#   o proprio certificado indica (a raiz continua tendo de ser confiavel)
TLS_COMPLETA_CADEIA = os.getenv("TLS_COMPLETA_CADEIA", "true").strip().lower() not in ("0", "false", "nao", "no", "off")
# Downloads ".zip" de tarefas montados ao mesmo tempo no painel (cada um le
# todos os arquivos da tarefa do disco); acima disso, "tente de novo"
ZIP_SIMULTANEOS = max(1, _int("ZIP_SIMULTANEOS", 2))

# Crawl diario das secretarias cadastradas (Beat). Desligue para rodar so as
# coletas automaticas de dados abertos abaixo.
# Fuso para o horario das agendas por fonte (Para: UTC-3, sem horario de verao)
AGENDA_UTC_OFFSET_HORAS = _int("AGENDA_UTC_OFFSET_HORAS", -3)
# Varredura diaria de TODOS os portais cadastrados (CELERY_BEAT_CRON). Desligada
# por padrao: so roda sozinho o que o usuario marcar na coluna "Agenda diaria" do
# painel. Ligue (true) so se quiser a varredura geral de madrugada.
BEAT_CRAWL_ENABLED = os.getenv("BEAT_CRAWL_ENABLED", "false").lower() == "true"

# Coleta automatica de datasets (API/PNCP/Diario). Horarios em UTC (BRT = UTC-3).
AUTO_DATASETS_ENABLED = os.getenv("AUTO_DATASETS_ENABLED", "false").lower() == "true"
AUTO_ORGAOS = [o.strip().upper() for o in os.getenv(
    "AUTO_ORGAOS", "DETRAN,PRODEPA,SEDUC,SEGUP,SESPA").split(",") if o.strip()]
# diario: todo dia (edicoes novas); mensais: semanal (competencia nova do mes)
AUTO_DIARIO_CRON = os.getenv("AUTO_DIARIO_CRON", "0 6 * * *")
AUTO_DIARIO_DATASETS = [d.strip() for d in os.getenv(
    "AUTO_DIARIO_DATASETS", "diario_oficial").split(",") if d.strip()]
AUTO_MENSAIS_CRON = os.getenv("AUTO_MENSAIS_CRON", "0 9 * * 1")
AUTO_MENSAIS_DATASETS = [d.strip() for d in os.getenv(
    "AUTO_MENSAIS_DATASETS",
    "folha,despesas,empenhos,pncp_contratos,transf_voluntarias").split(",") if d.strip()]

# API de dados abertos do Portal da Transparencia (folha de pagamento)
FOLHA_API_BASE = os.getenv(
    "FOLHA_API_BASE",
    "https://api-servidores-publicos.sistemas.pa.gov.br/dados-transparencias",
)
FOLHA_PAGE_SIZE = _int("FOLHA_PAGE_SIZE", 1000)
FOLHA_PAGE_DELAY_SECONDS = _int("FOLHA_PAGE_DELAY_SECONDS", 1)
DESPESAS_API_BASE = os.getenv(
    "DESPESAS_API_BASE",
    "https://api-despesas-publicas.sistemas.pa.gov.br/despesas",
)
# APIs tematicas adicionais (hosts raiz)
# Tribunal de Justica do Para (folha) — coleta lenta (~6 s/pagina): paginas em paralelo
MPPA_QLIK_WSS = os.getenv("MPPA_QLIK_WSS", "wss://portaltransparencia.mppa.mp.br")
MPPA_QLIK_ORIGIN = os.getenv("MPPA_QLIK_ORIGIN", "https://portaltransparencia.mppa.mp.br")
SIGPLAN_BASE = os.getenv("SIGPLAN_BASE", "https://www.sistemas.pa.gov.br")
TCM_BASE = os.getenv("TCM_BASE", "https://www.tcmpa.tc.br")
ALEPA_SIGEP_BASE = os.getenv("ALEPA_SIGEP_BASE", "https://sigep.alepa.pa.gov.br")
ALEPA_SIGEP_CONCURRENCY = _int("ALEPA_SIGEP_CONCURRENCY", 4)
ALEPA_DASH_BASE = os.getenv("ALEPA_DASH_BASE", "https://alepa.quartertec.com.br")
DPEPA_API_BASE = os.getenv("DPEPA_API_BASE", "https://services.defensoria.pa.def.br/api-transparencia/v2")
TJPA_BASE = os.getenv("TJPA_BASE", "https://apps.tjpa.jus.br")
TJPA_THEMA_BASE = os.getenv("TJPA_THEMA_BASE", "https://tjpa.thema.inf.br")
TJPA_PORTAL_BASE = os.getenv("TJPA_PORTAL_BASE", "https://www.tjpa.jus.br")
TJPA_CONCURRENCY = _int("TJPA_CONCURRENCY", 3)
TJPA_MAX_PAGINAS = _int("TJPA_MAX_PAGINAS", 0)  # 0 = todas; so p/ testes
EMPENHOS_API_BASE = os.getenv("EMPENHOS_API_BASE", "https://api-notas-empenho.sistemas.pa.gov.br")
TRANSF_REC_API_BASE = os.getenv("TRANSF_REC_API_BASE", "https://api-transferencia-recursos.sistemas.pa.gov.br")
RECEITAS_API_BASE = os.getenv("RECEITAS_API_BASE", "https://api-receitas-publicas.sistemas.pa.gov.br")
DIARIAS_API_BASE = os.getenv("DIARIAS_API_BASE", "https://api-despesas-diarias.sistemas.pa.gov.br")
SUPRIMENTO_API_BASE = os.getenv("SUPRIMENTO_API_BASE", "https://api-suprimento-fundos.sistemas.pa.gov.br")
OBRAS_API_BASE = os.getenv("OBRAS_API_BASE", "https://api-obras-publicas.sistemas.pa.gov.br")
AREAS_API_BASE = os.getenv("AREAS_API_BASE", "https://api-areas-tematicas.sistemas.pa.gov.br")
BENS_MOVEIS_API_BASE = os.getenv("BENS_MOVEIS_API_BASE", "https://api-bens-moveis.sistemas.pa.gov.br")
BENS_IMOVEIS_API_BASE = os.getenv("BENS_IMOVEIS_API_BASE", "https://api-bens-imoveis.sistemas.pa.gov.br")
TRANSF_VOL_API_BASE = os.getenv("TRANSF_VOL_API_BASE", "https://api-transferencias-voluntarias.sistemas.pa.gov.br")
# PNCP — Portal Nacional de Contratacoes Publicas (Lei 14.133/21)
# consulta = dados; pncp-api = arquivos de documento (edital/ata/contrato)
# https: mesma listagem do http (conferido), sem o PDF trafegar em claro
IOEPA_BASE = os.getenv("IOEPA_BASE", "https://www.ioepa.com.br")
PNCP_API_BASE = os.getenv("PNCP_API_BASE", "https://pncp.gov.br/api/consulta/v1")
PNCP_FILES_BASE = os.getenv("PNCP_FILES_BASE", "https://pncp.gov.br/pncp-api/v1")

# Espelho no Google Drive (pasta por sigla) — service account JSON
GDRIVE_ENABLED = os.getenv("GDRIVE_ENABLED", "false").lower() in ("1", "true", "yes")
GDRIVE_CREDENTIALS_PATH = os.getenv(
    "GDRIVE_CREDENTIALS_PATH", "/secrets/gdrive.json"
)
GDRIVE_ROOT_FOLDER_ID = os.getenv("GDRIVE_ROOT_FOLDER_ID", "")

Q_DISCOVERY = "q.discovery"
Q_DOWNLOAD = "q.download"
Q_DEAD = "q.dead"
# tarefas curtas de controle (agenda, reconciliador): fila e worker proprios
# para nao esperar atras de milhares de paginas na q.discovery
Q_CONTROL = "q.control"
DLX_EXCHANGE = "scraper.dlx"
EXCHANGE = "scraper"
