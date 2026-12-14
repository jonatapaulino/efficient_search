# Instalar no servidor (para quem administra a máquina)

Sistema de coleta de dados públicos do Pará (Portal da Transparência, Diário Oficial, PNCP, portais de secretarias). Tudo roda em Docker Compose.

## O que sobe
| Serviço | Imagem | Para que |
|---|---|---|
| `postgres` | postgres:16-alpine | banco (histórico, fila de coletas) |
| `rabbitmq` | rabbitmq:3.13-management | filas de tarefas |
| `browserless` | browserless/chrome (digest fixo) | Chrome headless para páginas com JavaScript |
| `api` | build local | painel web + API (porta 8000) |
| `worker-discovery`, `worker-download`, `worker-control` | build local | coletores |
| `beat` | build local | agendador |
| `flower` | build local | monitor dos workers (opcional; senha em `FLOWER_BASIC_AUTH`) |

O `browserless` fica numa rede própria (`navegador`) com a API e os workers que o chamam: o Chrome abre páginas de terceiros e não alcança o banco, as filas nem o Flower, e a API recusa qualquer pedido que chegue dele.

**Recursos**: ~4 GB de RAM, 2–4 núcleos. Disco: o que for baixado (hoje ~18 GB, deve crescer para algumas centenas de GB).

**Rede**: só tráfego de saída (HTTPS para `*.sistemas.pa.gov.br`, `ioepa.com.br`, `pncp.gov.br` e portais `*.pa.gov.br`). Nenhuma porta precisa ficar aberta para fora: todas são publicadas só em `127.0.0.1`.

## Passo a passo
```bash
git clone https://github.com/jonatapaulino/scraping-para.git
cd scraping-para
cp .env.example .env
```

No `.env`, ajuste:
```bash
# senhas novas (instalação limpa: pode e deve trocar as padrão). Só letras e
# números (vão dentro de URLs). Gerar: openssl rand -hex 18
POSTGRES_PASSWORD=<senha forte>
RABBITMQ_PASS=<senha forte>
BROWSERLESS_TOKEN=<token qualquer>
FLOWER_BASIC_AUTH=admin:<senha forte>

# pasta onde os arquivos baixados ficam (ÚNICA cópia). Ideal: um diretório
# que o usuário jonata enxergue na home dele, para acompanhar os arquivos.
DOWNLOADS_DIR=/caminho/no/host/jonata/scraper-downloads

# containers sem root, com o dono da pasta acima (recomendado em instalação nova):
APP_UID=<saída de id -u do dono da pasta>
APP_GID=<saída de id -g do dono da pasta>

# painel publicado por túnel/proxy com outro nome (ex.: Cloudflare Tunnel):
PAINEL_HOSTS=painel-jonata.npca.tec.br
```

As senhas do Postgres e do RabbitMQ são gravadas por eles na **primeira** subida: numa instalação que já rodou, trocar só no `.env` quebra a conexão — veja "Senhas" no README.

Subir (imagem publicada pelo CI; troque por `--build` para montar localmente):
```bash
./deploy/atualizar.sh
curl -s localhost:8000/health    # {"status":"ok", ...}
```

O painel fica em `http://127.0.0.1:8000/ui` **na própria máquina**. Ele **não tem login**, então não deve ser exposto sem proteção. Para o usuário acessar, escolha uma das opções:
- **Cloudflare Tunnel + Access** (como já é feito com o SSH): publicar `http://localhost:8000` num hostname, por exemplo `painel-jonata.npca.tec.br`, protegido por uma política do Access só para o e-mail dele. **Ponha esse nome em `PAINEL_HOSTS`** — o painel recusa pedidos com nomes que não conhece;
- ou deixar a porta 8000 acessível a partir do container SSH dele, que então acessa por túnel SSH (`ssh -L 8000:<host>:8000 ...`).

**Coleta de endereços internos**: o sistema não acessa a rede do Docker, `localhost`, `host.docker.internal` nem metadados da nuvem. Se algum portal a coletar estiver na rede interna do servidor, libere-o em `DESTINOS_PERMITIDOS` (nomes, IPs ou CIDR, separados por vírgula).

**Explorador de arquivos** (`http://localhost:8001` pelo `abrir-painel-servidor.bat`): a cópia que roda no servidor é `~/scraper-explorar.py`. Ao atualizar o sistema, copie de novo `ferramentas/explorar_arquivos.py` para lá (ele não vem na imagem).

## Operação
- **Versão**: cada versão publicada tem uma Release no GitHub (com o que mudou) e uma imagem `ghcr.io/jonatapaulino/scraping-para:X.Y.Z`. A versão em uso aparece no topo do painel e no `/health`.
- **Atualizar** (na pasta do projeto):
  ```bash
  ./deploy/atualizar.sh          # última versão publicada
  ./deploy/atualizar.sh 1.5.0    # versão específica (também para voltar atrás)
  ```
  O script só **baixa**: a imagem do ghcr.io e o compose da tag. Ele confere o `/health` e, se a versão nova não ficar saudável em ~2 min, **volta sozinho** para a anterior. Nada é exposto: não há webhook, Watchtower nem acesso de fora.
- **Voltar para uma versão anterior às correções de segurança** (as que guardam a conexão do Google e a senha do e-mail no volume `segredos-data`): a versão antiga procura esses dados no lugar antigo e não acha — depois de voltar, **conecte a conta Google de novo** no painel e **redigite a senha do e-mail** em *Envios e avisos* → *Aviso por e-mail*. O banco continua compatível (as mudanças nele só acrescentam colunas e tabelas).
- **Mudanças de configuração nesta versão**: `ANEXO_MAX_BYTES` passou a se chamar `ARQUIVO_MAX_BYTES` (vale para todos os arquivos baixados; padrão 1 GiB); destinos internos passaram a ser bloqueados (veja `DESTINOS_PERMITIDOS` acima).
- **Bases grandes** (ex.: vacinação, um `.zip` de até 2 GB por mês): o padrão de `ARQUIVO_MAX_BYTES` (1 GiB) recusa o arquivo com o motivo — aumente no `.env` se quiser essas bases. O `.zip` fica no disco só durante a leitura; o CSV de dentro é lido em fluxo, sem ser gravado (teto `DESCOMPACTADO_MAX_BYTES`).
- **TLS**: nada a configurar. `TLS_CIFRAS_ANTIGAS` e `TLS_COMPLETA_CADEIA` já vêm ligados e não desligam a conferência do certificado (veja *Segurança* no `README.md`).
- **Antes de atualizar uma instalação que já roda para esta versão**:
  - painel aberto por um nome (Cloudflare Tunnel, proxy): ponha esse nome em `PAINEL_HOSTS` no `.env` **antes** — senão o painel responde 403 a quem o abre pelo nome;
  - troque o `BROWSERLESS_TOKEN` se ainda for o padrão (`scraper`);
  - atualize pelo `./deploy/atualizar.sh` (ele traz o `docker-compose.yml` da versão): a conexão do Google e a senha do e-mail passam para o volume `segredos-data` na primeira leitura;
  - o RabbitMQ é recriado (mudou o `consumer_timeout`): as filas ficam no volume, e o que estava rodando volta para a fila e é refeito.
- **Primeira vez com o script**: `git pull` para trazê-lo, depois `./deploy/atualizar.sh`.
- **Reinício**: todos os serviços usam `restart: unless-stopped` e voltam sozinhos depois de um reboot.
- **Logs**: `docker compose logs -f api worker-download`.
- **Parar**: `docker compose down`. Os dados ficam nos volumes `postgres-data`/`rabbitmq-data`/`segredos-data` e na pasta `DOWNLOADS_DIR`.
- **Avisos de segurança no log da API** ao subir ("senha padrão", "Flower sem senha"): veja "Senhas" no README.

## Migração dos dados que já existem
Depois de subir, o banco e os arquivos atuais vêm do computador do Jonatã (um dump do Postgres e a pasta `downloads/`). Isso é feito em conjunto, num segundo momento.
