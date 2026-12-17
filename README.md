# Coletor de Dados Públicos

> **Projeto independente e não oficial.** Não tem vínculo com o Governo do Estado do Pará nem com nenhum órgão público. Ele apenas coleta dados que já são públicos (Portal da Transparência, Diário Oficial, PNCP e portais oficiais), respeitando os limites de acesso.

[![CI/CD](https://github.com/jonatapaulino/scraping-para/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/jonatapaulino/scraping-para/actions/workflows/ci-cd.yml) [![Release](https://img.shields.io/github/v/release/jonatapaulino/scraping-para?label=vers%C3%A3o)](https://github.com/jonatapaulino/scraping-para/releases)

> Versões, testes e publicação são automáticos (GitHub Actions + semantic-release): veja [`FLUXO-DE-MUDANCA.md`](FLUXO-DE-MUDANCA.md). Instalação e atualização no servidor: [`INSTALAR-NO-SERVIDOR.md`](INSTALAR-NO-SERVIDOR.md).

Malha de web scraping distribuída, orientada a eventos, para extrair documentos (PDFs) de portais governamentais do Estado do Pará.

Você cadastra secretarias, dispara raspagens (manual ou agendada) e os PDFs caem automaticamente em `downloads/<sigla>/<ano>/` — uma cópia só, com deduplicação por SHA-256 (o MinIO das primeiras versões não existe mais).

## Arquitetura

```
┌──────────┐   ┌────────────┐   ┌──────────────────┐   ┌────────────┐
│ FastAPI  │──▶│  RabbitMQ  │──▶│ worker-discovery │──▶│  RabbitMQ  │
│ (API+UI) │   │q.discovery │   │ (httpx/BS4 +     │   │ q.download │
└──────────┘   └────────────┘   │  Browserless)    │   └─────┬──────┘
      │                        └──────────────────┘         │
      │                                                     ▼
      │                        ┌────────────┐   ┌──────────────────┐
      │                        │    DLX     │◀──│ worker-download  │
      │                        │  (q.dead)  │   │ (magic bytes,    │
      │                        └────────────┘   │  SHA-256, retry) │
      ▼                                         └───────┬──────────┘
┌────────────┐   ┌──────────┐                           │
│ PostgreSQL │   │   Beat   │                           ▼
│ (metadados)│   │ (agenda) │              ┌─────────────────────────┐
└────────────┘   └──────────┘              │ downloads/ (uma cópia)  │
                                           └─────────────────────────┘
```

| Serviço | Papel | Porta |
|---|---|---|
| `api` | FastAPI — REST + dashboard em `/ui` | 8000 |
| `worker-discovery` | Navega páginas, extrai links PDF e links internos | — |
| `worker-download` | Baixa PDFs, valida `%PDF-`, deduplica, grava na pasta de downloads; envia ao Drive (rclone) | — |
| `worker-control` | Tarefas curtas de controle (agenda diária, reconciliador) na fila `q.control` — não esperam atrás do crawl | — |
| `beat` | Dispara jobs para secretarias ativas (cron) | — |
| `rabbitmq` | Filas `q.discovery`, `q.download` + DLX `q.dead` | 5672 / 15672 |
| `postgres` | Metadados: secretarias, jobs, documentos, páginas | 5432 |
| `browserless` | Chrome headless p/ páginas com JS — numa rede própria (`navegador`), sem acesso ao banco, às filas e ao Flower | 3000 |
| `flower` | Monitor dos workers Celery (com senha: `FLOWER_BASIC_AUTH`) | 5555 |

## Subindo o sistema

Pré-requisito: Docker Desktop rodando.

```bash
git clone https://github.com/jonatapaulino/scraping-para.git
cd scraping-para
```

**Windows:** duplo clique em `iniciar.bat` (na primeira vez cria o `.env` com senhas aleatórias, sobe tudo e abre o painel). `parar.bat` desliga.

**Manual:**

```bash
cp .env.example .env   # troque as senhas (veja "Senhas") antes da primeira subida
docker compose up -d --build
```

Todas as portas ficam **só neste computador** (`127.0.0.1`) — ninguém na mesma rede Wi-Fi alcança o banco, as filas ou o painel. Para abrir o painel a outros aparelhos da rede, defina `PAINEL_BIND=0.0.0.0` no `.env` (o painel não tem login: só faça isso em rede confiável). Painel publicado com outro nome (túnel/proxy, ex.: Cloudflare Tunnel): ponha o nome em `PAINEL_HOSTS` — pedidos com nome desconhecido são recusados.

| Acesso | URL | Login |
|---|---|---|
| **Painel** | http://localhost:8000/ui | — |
| API docs | http://localhost:8000/docs | — |
| Flower | http://localhost:5555 | `FLOWER_BASIC_AUTH` do `.env` (sem ela, sem login) |
| RabbitMQ | http://localhost:15672 | `RABBITMQ_USER` / `RABBITMQ_PASS` do `.env` |

### Senhas

O `.env.example` traz `scraper` como senha do RabbitMQ, do Postgres e do Chrome headless — a API avisa no log enquanto alguma continuar assim, e também quando o Flower está sem senha.

- **Instalação nova**: troque `RABBITMQ_PASS`, `POSTGRES_PASSWORD` e `BROWSERLESS_TOKEN` **antes da primeira subida** e defina `FLOWER_BASIC_AUTH=usuario:senha`. No Windows, o `iniciar.bat` faz isso sozinho ao criar o `.env`.
- **Instalação que já rodou**: o RabbitMQ e o Postgres gravam a senha na primeira subida — trocar só no `.env` quebra a conexão. Troque nos dois lados:
  ```bash
  docker compose exec rabbitmq rabbitmqctl change_password scraper '<nova>'
  docker compose exec postgres psql -U scraper -d scraper -c "ALTER USER scraper PASSWORD '<nova>'"
  # depois ponha as mesmas senhas no .env e recrie os serviços:
  docker compose up -d
  ```
  `BROWSERLESS_TOKEN` e `FLOWER_BASIC_AUTH` mudam só no `.env` (+ `docker compose up -d`). Não deixe `FLOWER_BASIC_AUTH=` ativa com valor vazio: o Flower passa a recusar todo mundo.

## Como usar

1. **Cadastrar** — seção *Secretarias*: sigla + URL base do portal (pode ser a home; o crawler navega links do mesmo domínio).
2. **Disparar** — seção *Iniciar raspagem*: marque a secretaria, ajuste a **profundidade** e clique **Disparar job** (uma vez — o job baixa todos os PDFs que encontrar).
3. **Acompanhar** — *Jobs recentes*: `RUNNING` → `COMPLETED`. Arquivos caem em `downloads/<sigla>/<ano>/`.
4. **Automático** — secretarias ativas entram na rodada do Beat (`CELERY_BEAT_CRON`, padrão 6h da manhã). Deduplicação por URL/SHA-256 garante só documentos novos.

### Filtro de PDFs (por fonte)

Por padrão o crawl só baixa PDFs com cara de material financeiro (`CRAWL_PDF_ALLOW`: edital, contrato, convênio…). Portais de **folha/remuneração** etc. ficam de fora — nesses casos defina o filtro da fonte no painel (campo *PDFs* ao cadastrar, ou ✎ na tabela): vazio = padrão · `*` = todos os PDFs do site · ou uma regex (ex.: `remunera|inativ`). Vale a partir da próxima tarefa. Expressão com repetição aninhada que trava (ex.: `(a+)+`) é recusada ao salvar; e cada link tem um tempo máximo de conferência (um filtro lento não trava o worker).

### Fonte de dados genérica (qualquer site, sem código)

Para sites que não são só lista de PDFs — painel, seção **⚙ Fonte de dados**:

- **Base pronta**: a lista no topo do formulário traz bases públicas já conferidas (Comex Stat, SIOPS, SIOPE, IBAMA, INCRA, SICAR, LDI, IPS, IFDM, Atlas da Violência…). Escolher uma preenche o formulário; as que não têm via automática (login, CAPTCHA, painel sem exportação) aparecem com o motivo e o jeito de obter. A lista fica em `app/catalogo_bases.py`.
- **API / JSON**: a URL devolve JSON; a lista de registros é achada sozinha (ou informe o caminho, ex.: `dados.itens`). Objetos aninhados viram colunas (`a.b`). `features.*.properties` pega o campo `properties` de cada item de `features` (serviços de mapas: fica sem a geometria).
- **Página com tabela (HTML)**: vira linhas/colunas (a maior tabela da página, ou o seletor CSS informado). Links dentro das células ganham uma coluna extra `<coluna> (link)`. Marque *página com JavaScript* se a tabela só aparece com JS (usa o Chrome headless).
- **Arquivo de dados**: a URL devolve um CSV ou uma planilha `.xlsx`, solto ou dentro de `.zip`/`.gz` — as linhas do arquivo viram as linhas da coleta. Separador (`;` `,` tab `|`) e codificação (UTF-8, Latin-1) são reconhecidos sozinhos. *Linha do cabeçalho*: onde estão os nomes das colunas, quando há título antes. *Onde estão os dados*: a aba da planilha (`IFDM*` = todas que começam assim, com a coluna `aba`) ou o arquivo dentro do `.zip` (vazio = a primeira aba / o maior arquivo). `.xls` antigo e `.ods` não são lidos — use *guardar o arquivo*.
- **Guardar o arquivo como está**: baixa o que a URL devolve (PDF, `.zip`, `.xls`, mapa…) sem ler por dentro, com a extensão certa. Na coleta seguinte, só baixa de novo se o arquivo mudou no site.
- **Paginação**: ponha `{page}` na URL (`https://x/api?pagina={page}`); anda até vir vazia/repetida ou até *páginas* (padrão **1**). Para sites que paginam por deslocamento, use `{offset}` e informe o *tamanho da página* (`…&startIndex={offset}&count=5000` → 0, 5000, 10000…). Se parar no limite com a última página cheia, a tarefa avisa no painel ("parou no limite de N página(s)") — aumente *páginas*.
- **Variáveis** (avançado): `nome = valores`, uma por linha, e `{nome}` no endereço — a coleta faz um pedido por valor (por combinação, se houver mais de uma) e o valor vira coluna. Valores: `a, b, c` · `2018..2025` · `municipios-pa` (os 144 códigos do IBGE, 7 dígitos; `municipios-pa-6` para 6 dígitos — a coluna `<nome>_nome` traz o nome do município). Combinação que o site não tem (HTTP 404) fica de fora, com aviso. `{todos-municipios-pa}` / `{todos-municipios-pa-6}` no endereço = todos os códigos num pedido só. Limite: `COLETA_MAX_COMBINACOES` (2000).
- **Filtro** (avançado): `coluna = valor`, uma condição por linha — só as linhas que passam em todas são guardadas (`SG_UF = PA` num arquivo do país inteiro). Também `!=`, `~` (contém), `!~`, `^=` (começa com) e `a|b`; sem diferença de maiúscula/acento. Coluna que não existe é erro, não "nenhuma linha".
- **Pedido por POST** (avançado): preencha o *corpo do pedido* (JSON ou formulário; aceita os mesmos marcadores do endereço).
- **Cabeçalhos** (avançado): `Authorization: Bearer …` etc. — vão só para o site da fonte (não seguem um redirecionamento para outro site).
- Use **🔍 Testar** antes de salvar: mostra colunas e amostra sem gravar nada (com variáveis, só o primeiro pedido; de arquivo grande, só o começo).
- Saída: um CSV por coleta em `downloads/<sigla>/<ano>/<sigla>-<data_hora>.csv`. Conteúdo idêntico ao da coleta anterior não gera arquivo novo. Célula que começa com `=`, `+`, `-`, `@` (fórmula no Excel) ganha um `'` na frente; números negativos ficam como estão.
- Para rodar todo dia sozinha, use a **⏰ Agenda diária** da fonte (ver abaixo).

### Agenda diária por fonte

Na tabela *Secretarias*, coluna **⏰ Agenda diária**: marque a caixa da fonte (portal de PDFs ou fonte de coleta) e escolha o horário — ela é raspada todo dia nesse horário (fuso `AGENDA_UTC_OFFSET_HORAS`, padrão `-3`, Brasília/Pará). O Beat confere a cada 5 minutos; se o computador/Docker estava desligado na hora, a fonte roda assim que ele voltar (uma vez por dia). Fonte desativada não roda. O **IOEPA (Diário Oficial)** também pode ser agendado: a cada dia coleta o ano corrente e baixa só as edições novas. Fontes com agenda própria ficam fora da rodada global (`CELERY_BEAT_CRON`/`BEAT_CRAWL_ENABLED`), para não rodar duas vezes.

### Profundidade (depth)

Distância em cliques da página cadastrada até a página que contém o link do PDF:

- `0` — só a página cadastrada
- `1` — ela + links diretos
- `2` — + segundo nível (padrão)
- `3-4` — varredura funda (portais onde docs ficam dentro de posts)

Dica: abra o portal e clique manualmente até achar a página com os PDFs — o número de cliques é a profundidade. Cada nível multiplica páginas visitadas (2 s/página por worker).

## Escalando

```bash
docker compose up -d --scale worker-discovery=4 --scale worker-download=8
```

## API (contratos)

| Endpoint | Descrição |
|---|---|
| `POST /api/v1/jobs/start` | `{"secretarias": ["SEFA"], "force_full_scrape": false, "max_depth": 2}` → 202 + job_ids (`max_depth` nulo usa o da secretaria) |
| `GET /api/v1/jobs/{id}/status` | Status e métricas do job |
| `GET /api/v1/jobs` | Lista de jobs recentes |
| `GET /api/v1/documents` | Paginado; filtros `secretaria_id`, `status_download` |
| `GET /api/v1/documents/{id}/file` | Abre o PDF (da pasta de downloads) |
| `GET/POST /api/v1/secretarias` | Lista / cadastra secretarias |
| `PATCH /api/v1/secretarias/{id}` | Ativa/desativa, edita `url_base`, `max_depth` e `pdf_filtro` |
| `DELETE /api/v1/secretarias/{id}` | Exclui a fonte e o histórico no banco (arquivos baixados ficam); recusa fontes do sistema e fontes com tarefa rodando |
| `POST /api/v1/coletas/testar` | Pré-visualiza uma fonte genérica (1ª página, sem gravar): colunas + primeiras linhas |
| `POST /api/v1/coletas` / `PUT /api/v1/coletas/{id}` | Cadastra / edita uma fonte genérica (`url`, `modo`, `caminho`, `max_paginas`, …) |
| `POST /api/v1/jobs/{id}/cancel` | Cancela job em andamento (`CANCELLED`); descarta pendentes e as tarefas ainda na fila viram no-op |
| `GET /api/v1/jobs/{id}/download` | `.zip` com todos os arquivos (PDF/CSV) baixados pelo job — sai enquanto é montado; no máximo `ZIP_SIMULTANEOS` ao mesmo tempo (acima disso, 429 "tente de novo") |
| `GET /api/v1/documents/{id}/file?download=true` | Baixa o arquivo (sem o parâmetro, abre no navegador) |
| `POST /api/v1/dead-letters/requeue` | Republica a `q.dead` na fila original |
| `GET /api/v1/transparencia/opcoes?dataset=` | Períodos publicados + órgãos do dataset |
| `POST /api/v1/transparencia/start` | `{"dataset": "despesas", "ano_ini": 2025, "mes_ini": 1, "ano_fim": 2025, "mes_fim": 3, "orgaos": ["SESPA"]}` → 202 (orgaos nulo = todos; siglas, não ids) |
| `GET /api/v1/overview` | Filas + agregados (cards do painel) |

## Configuração (.env)

| Variável | Padrão | Descrição |
|---|---|---|
| `BEAT_CRAWL_ENABLED` | `false` | `true` = varre **todos** os portais no horário de `CELERY_BEAT_CRON`. Padrão: só roda sozinho o que tiver **⏰ Agenda diária** marcada no painel |
| `CELERY_BEAT_CRON` | `0 6 * * *` | Horário da varredura geral (só com `BEAT_CRAWL_ENABLED=true`; UTC) |
| `DISCOVERY_MAX_DEPTH` | `2` | Profundidade padrão (jobs sem `max_depth`) |
| `DISCOVERY_DELAY_SECONDS` / `DOWNLOAD_DELAY_SECONDS` | `2` | Rate limit por worker |
| `MAX_RETRIES` / `RETRY_BASE_SECONDS` | `5` / `120` | Backoff exponencial → DLX |
| `CRAWL_DEDUP_HOURS` | `20` | Janela de dedup de páginas — após ela, re-raspa nas próximas rodadas |
| `DOC_ORPHAN_HOURS` / `JOB_STALL_HOURS` | `8` / `24` | Reconciliador: PENDING/RUNNING sem atividade além do limite → `FAILED` (só com as filas vazias) |
| `ORPHAN_MAX_HOURS` | `72` | Acima disso o reconciliador age mesmo com fila cheia |
| `RECONCILE_CRON` | `*/30 * * * *` | Frequência do reconciliador no Beat |
| `TAREFA_LIMITE_BRANDO_S` / `TAREFA_LIMITE_S` | `12600` / `13800` | Tempo máximo de uma tarefa (bem abaixo das 12 h do `consumer_timeout` do RabbitMQ); no brando ela fecha o que faz ou continua numa tarefa nova |
| `MAX_CONTINUACOES` / `MAX_REENTREGAS` | `20` / `5` | Continuações de uma coleta longa / voltas à fila de uma mensagem que derruba o worker (depois: fila de erros) |
| `DOWNLOADS_DIR` | `./downloads` | Pasta dos arquivos no computador/servidor (`ARQUIVOS_DIR` = a mesma vista de dentro dos containers; `LOCAL_EXPORT_DIR` é o nome antigo) |
| `SEGREDOS_DIR` | `/segredos` | Autorização do Drive e senha do e-mail (volume `segredos-data`, fora da pasta de arquivos) |
| `SEED_SECRETARIAS` | — | `SIGLA=url;SIGLA2=url2` p/ cadastrar no boot |
| `PROXY_POOL` | — | Proxies separados por `;` ou `,` p/ discovery |
| `DESTINOS_PERMITIDOS` | — | Destinos internos que a coleta PODE acessar (nomes, IPs ou CIDR separados por vírgula) — ver *Segurança* |
| `ARQUIVO_MAX_BYTES` / `RESPOSTA_MAX_BYTES` | 1 GiB / 100 MB | Maior arquivo baixado / maior página ou resposta lida para a memória (acima: falha com o motivo). `ANEXO_MAX_BYTES` virou `ARQUIVO_MAX_BYTES` |
| `DESCOMPACTADO_MAX_BYTES` | 16 GiB | Coleta de arquivo de dados: maior CSV/planilha aceito dentro de um `.zip` (é lido em fluxo, sem ir para o disco) |
| `COLETA_MAX_COMBINACOES` | `2000` | Coleta genérica com variáveis: máximo de pedidos (combinações) numa fonte |
| `TLS_CIFRAS_ANTIGAS` / `TLS_COMPLETA_CADEIA` | `true` / `true` | Ajustes do TLS da coleta, sempre com o certificado conferido — ver *Segurança*. `false` volta ao comportamento antigo |
| `ZIP_SIMULTANEOS` | `2` | Downloads `.zip` de tarefas ao mesmo tempo |
| `PAINEL_BIND` | `127.0.0.1` | Endereço do painel; `0.0.0.0` abre para a rede local |
| `PAINEL_HOSTS` | — | Nomes extras pelos quais o painel é aberto (túnel/proxy) |
| `FLOWER_BASIC_AUTH` | — | `usuario:senha` do Flower |
| `APP_UID` / `APP_GID` | — (root) | Roda os containers sem root com esse usuário (ver *Segurança*) |
| `FOLHA_API_BASE` / `DESPESAS_API_BASE` | api-servidores… / api-despesas… | Endpoints das APIs da transparência |
| `FOLHA_PAGE_SIZE` / `FOLHA_PAGE_DELAY_SECONDS` | `1000` / `1` | Tamanho de página e pausa entre páginas |
| `GDRIVE_ENABLED` / `GDRIVE_ROOT_FOLDER_ID` | `false` / — | Espelho no Drive (ver seção) |
| `GDRIVE_CREDENTIALS_PATH` | `/secrets/gdrive.json` | JSON da service account |

## Google Drive

Há duas formas, independentes:

- **Enviar pelo painel (recomendado)** — seção *☁ Enviar para o Google Drive*: conecta uma conta Google uma vez (código do `rclone authorize "drive"`) e envia a pasta inteira ou a de um órgão para a pasta do Drive escolhida, só o que ainda não está lá. Passo a passo no [`GUIA-DE-USO.md`](GUIA-DE-USO.md). A autorização fica no volume `segredos-data` (`SEGREDOS_DIR`), fora da pasta de arquivos (que é a pasta enviada), e o envio só é aceito quando pedido pelo próprio painel — um site aberto no mesmo navegador não consegue disparar.
- **Espelho automático por service account (antigo)** — descrito abaixo.

### Espelho por service account

Cada arquivo concluído também pode subir ao Google Drive, organizado por sigla:

```
<pasta-raiz>/seduc/2024/decreto.pdf
<pasta-raiz>/folha/2025/01/folha-2025-01-todos.csv
```

Setup (uma vez):

1. No Google Cloud Console: crie uma **service account** e baixe a chave JSON para `./secrets/gdrive.json`
2. No Drive: compartilhe a pasta-raiz com o **email da service account** (editor)
3. Copie o ID da pasta-raiz (na URL: `drive.google.com/drive/folders/<ID>`) para `GDRIVE_ROOT_FOLDER_ID` e ative `GDRIVE_ENABLED=true`
4. `docker compose up -d --build` (recreate do worker-download)

Comportamento: pastas por sigla são achadas/criadas automaticamente dentro da raiz; re-upload sobrescreve o arquivo de mesmo nome; falha no Drive **não** marca o documento como falho (o arquivo já está na pasta de downloads — o upload é best-effort e logado).

## Dados abertos do Portal da Transparência

Além do crawl de PDFs, o sistema coleta datasets das **APIs de dados abertos** do Portal da Transparência — sem navegação, sem captcha: os endpoints públicos devolvem JSON e o sistema gera o CSV.

Datasets disponíveis (`app/transparencia.py` — adicionar um novo = funções cliente em `app/datasets.py` + 1 linha no registro):

| Dataset | Unidade | Conteúdo |
|---|---|---|
| `folha` | mês | folha de pagamento por servidor (paginado por órgão) |
| `despesas` | mês | execução orçamentária por órgão (orçado → empenhado → liquidado → pago) |
| `empenhos` | mês | notas de empenho (número, credor, valores) — mês inteiro num GET |
| `receitas` | mês | arrecadação por órgão (previsto inicial/atualizado → realizado) |
| `transf_recursos` | mês | transferências a municípios (paginação por ano; mês filtrado no cliente) |
| `bens_moveis` | mês | patrimônio por órgão: quantitativo, valor origem/atual, depreciação |
| `diarias` | intervalo | diárias de viagem — **um CSV por job** (API não filtra por período; 1,4 mi linhas varridas com filtro local por `dt_diaria`) |
| `suprimento` | ano | ordens bancárias de suprimento de fundos |
| `obras` | ano | obras públicas (situação, valores, município) |
| `areas` | ano | convênios por área temática (SAÚDE/SANEAMENTO/EDUCAÇÃO) |
| `bens_imoveis` | snapshot | inventário de imóveis ativos+inativos (sem período) |
| `transf_voluntarias` | snapshot | instrumentos/convênios vigentes (sem período) |

Indisponíveis (sem API alcançável — endpoints não respondem): `compras`, `planejamento`.

- **Painel**: seção *Dados abertos* — escolha o dataset, o intervalo e os órgãos (ou todos) e clique *Coletar*
- **Fila automática**: *➕ Pôr na fila* em vez de *Coletar* — as coletas rodam uma por vez, em ordem, e a próxima começa sozinha quando a anterior termina (`avancar_fila` no `worker-control`, a cada minuto). Falha não trava a fila; sem *recoletar*, partes que já deram certo são puladas e só as que falharam são refeitas. API: `GET/POST /api/v1/fila`, `DELETE /api/v1/fila/{id}`, `POST /api/v1/fila/limpar`
- **Unidade = um CSV por órgão**: cada órgão selecionado gera um arquivo próprio; "todos" expande para **um CSV por órgão do período**
- **Saída**: `downloads/<SIGLA>/<dataset>/<recorte>/<dataset>-<recorte>-<SIGLA>.csv` (UTF-8 com BOM) — pasta por sigla, igual ao crawl de PDFs
  - a pasta usa a **sigla oficial** (a da API de despesas), sem acento nem espaço: nomes por extenso, siglas de outras APIs e apelidos (`PCPA`, `Casa Civil`, `FSCMP`…) caem na mesma pasta. A tabela `APELIDOS` em `app/transparencia.py` lista as equivalências
  - datasets sem órgão ou varredura única (`diarias` com "todos") → `downloads/<dataset>/<recorte>/`
  - as colunas do CSV são a união de todas as linhas (campo que só aparece em parte dos registros não é descartado)
  - órgão sem nenhum registro no período fica como **Sem dados** (não conta como falha). Resposta fora do formato esperado, página de erro ou API fora do ar contam como **falha** com o motivo — não como "sem dados"
- **Documentos PDF**: `transf_voluntarias` também baixa termo + plano de trabalho de cada convênio em `<SIGLA DO CONCEDENTE>/transf_voluntarias/documentos/<nº convênio>/{termo,plano_trabalho}.pdf` (dedup por hash quando os dois ids apontam pro mesmo arquivo)
- **Dedup**: cada (dataset × mês × seleção) é um documento — recoletar exige marcar *recoletar*
- A fonte aparece como `TRANSPARENCIA` (tipo `api`) — não entra nas rodadas de crawl do Beat
- Tuning: `FOLHA_PAGE_SIZE` (registros/página), `FOLHA_PAGE_DELAY_SECONDS` (pausa entre páginas)

## Resiliência

- **Magic bytes**: só grava arquivos que começam com `%PDF-`
- **Um caminho por URL**: o nome do PDF ganha um sufixo curto da URL (`edital__3fa2c1d0.pdf`) — dois arquivos de mesmo nome no mesmo ano não se sobrescrevem. O ano também é lido de pastas `AAAA-MM` (ex.: `/files/2023-01/`)
- **Contador de progresso idempotente**: um documento só desconta a pendência do job ao sair de `PENDING` — reentrega, reprocesso da fila de erros e o reconciliador não descontam duas vezes
- **Dedup**: URL de origem e SHA-256 únicos — jobs repetidos não baixam de novo
- **Re-crawl**: páginas deduplicadas expiram após `CRAWL_DEDUP_HOURS` — rodadas agendadas descobrem documentos novos em páginas já conhecidas
- **Cancelar**: interrompe também os loops longos (PDFs anexos do Diário/PNCP/convênios); documentos que já tinham arquivo continuam como baixados
- **Sem baixar de novo**: com *recoletar*, o PDF só é baixado se o site informar tamanho/data diferentes (requisição `HEAD`); fonte excluída e recadastrada reaproveita os arquivos já guardados (mesmo tamanho) em vez de duplicar
- **Retry**: 5 tentativas com backoff `120s × 2ⁿ` (máx. 1h); 4xx é falha terminal; falhas de rede também são retriáveis
- **DLX**: tarefas esgotadas vão para `q.dead` (visível no painel, reprocessável pelo botão *reprocessar*)
- **Reconciliador**: task periódica do Beat marca documentos `PENDING` órfãos e jobs `RUNNING` zumbis (sem nenhuma atividade há `JOB_STALL_HOURS`) como `FAILED` — coletas longas que seguem trabalhando não são interrompidas
- **Tarefas longas**: limite de tempo abaixo do `consumer_timeout` do RabbitMQ; anexos que não couberem continuam numa tarefa nova (os já baixados são pulados)
- **Tetos**: arquivo maior que `ARQUIVO_MAX_BYTES` ou página maior que `RESPOSTA_MAX_BYTES` vira falha com o motivo, em vez de encher o disco/a memória
- **TLS**: o certificado do site é sempre conferido. Dois ajustes, os mesmos dos navegadores, fazem funcionar sites oficiais que antes falhavam: cifras RSA+AES-GCM como último recurso (servidores antigos, ex.: SICAR) e, quando o site não manda o certificado intermediário (ex.: INEP), a busca dele no endereço que o próprio certificado indica — só é aceito se fecha a cadeia até uma raiz em que o sistema já confia. Certificado vencido, autoassinado ou de outro site continua recusado
- **Re-download**: arquivo que mudou no site e cujo arquivo antigo é usado por outro documento (cópia idêntica) ganha um caminho próprio (`…__v<hash>.pdf`) — o do outro não é sobrescrito
- **JS**: páginas sem links no HTML bruto são rerenderizadas via Browserless

## Segurança

- **Sem acesso à rede interna**: crawl, downloads, coleta genérica e o Chrome headless não acessam os serviços do próprio sistema (rabbitmq, postgres, flower, a rede do Docker), `localhost`, `host.docker.internal` nem os metadados da nuvem (169.254.x) — nem por redirecionamento, nem por DNS que aponte para dentro. A intranet comum (10.x, 172.16–31.x, 192.168.x fora da rede do Docker) continua liberada. Destino interno que **deve** ser coletado: `DESTINOS_PERMITIDOS` no `.env`.
- **Painel**: recusa pedidos de outros sites (proteção contra CSRF) e nomes desconhecidos (`PAINEL_HOSTS`); não tem login — publique só atrás de túnel/proxy com autenticação.
- **Segredos** (autorização do Drive, senha do e-mail) ficam no volume `segredos-data`, fora da pasta de arquivos (que é servida e enviada ao Drive). Eles saem do lugar antigo só quando o volume existe: use o `docker-compose.yml` da mesma versão da imagem (o `deploy/atualizar.sh` já faz isso). O token do Chrome headless não aparece nas mensagens de erro.
- **Chrome headless (browserless)**: fica numa rede própria (`navegador`), junto só do painel e dos workers que o usam — não alcança o banco nem as filas, e o painel recusa qualquer pedido que chegue dele. Roda sem nenhuma permissão especial do sistema (`cap_drop: ALL`, `no-new-privileges`). **Troque o `BROWSERLESS_TOKEN`**: as proteções contra endereços internos valem para as páginas que a coleta abre, e o token é o que impede outra sessão do Chrome de ser aberta sem elas.
- **Containers sem root (opcional)**: com `APP_UID`/`APP_GID` no `.env` (no servidor: `id -u` / `id -g`), os containers rodam com esse usuário; na primeira subida os arquivos de `downloads/` e dos segredos passam para esse dono (pode demorar com muitos arquivos) e fica gravado o marcador `downloads/.dono-<uid>-<gid>`: nas subidas seguintes só o primeiro nível é conferido. Comandos manuais também devem rodar com esse usuário — `docker compose exec -u <APP_UID>:<APP_GID> ...` —, senão o que eles criam fica do root; se já rodou como root, apague `downloads/.dono-*` e reinicie (`docker compose restart`) para conferir tudo de novo. O `./secrets/gdrive.json` (service account) precisa ser legível por ele. Sem as variáveis, tudo roda como root, como antes.
- **Explorador de arquivos do servidor** (`ferramentas/explorar_arquivos.py`): só leitura, só pelo próprio computador (túnel SSH), sem pastas ocultas e com HTML/SVG só como download.

## Juntar pastas de órgão duplicadas (uma vez, após atualizar)

Versões antigas criavam pastas diferentes para o mesmo órgão (`IDEFLORBIO`, `IDEFLOR_-_BIO`, nomes com acento quebrado como `AG_NCIA_...`). O script abaixo junta tudo na pasta da sigla oficial — em `downloads/` e no banco (o banco é atualizado antes de cada arquivo sair do lugar; se cair no meio, rode de novo). Ele **só simula** sem `--aplicar` e nunca sobrescreve um arquivo diferente (conflitos ficam onde estão e aparecem no relatório):

```bash
docker compose exec worker-download python -m app.juntar_pastas            # mostra o plano
docker compose exec worker-download python -m app.juntar_pastas --aplicar  # executa
```

Com `APP_UID`/`APP_GID` no `.env`, acrescente `-u <APP_UID>:<APP_GID>` depois de `exec` (ex.: `docker compose exec -u 1000:1000 worker-download ...`): as pastas criadas pelo script ficam com o dono certo.

## Estrutura

```
app/
├── main.py          # FastAPI: app, /ui estático, avisos de senha padrão
├── entrada.py       # ENTRYPOINT da imagem (opção de rodar sem root)
├── routers.py       # contratos /api/v1
├── celery_app.py    # Celery + beat schedule
├── tasks.py         # discover_page / download_document / datasets / coleta
├── coletores_comum.py # requisição com novas tentativas, paginação, erros dos coletores
├── rede.py          # bloqueio de destinos internos (crawl, downloads, Chrome)
├── seguranca.py     # painel: origem e Host dos pedidos
├── segredos.py      # autorização do Drive e senha do e-mail (fora da pasta de arquivos)
├── juntar_pastas.py # manutenção: junta pastas de órgão duplicadas
├── models.py        # secretaria, scraping_job, documento (SQLAlchemy)
├── broker.py        # declaração das filas + DLX
├── storage.py       # pasta de downloads (gravação atômica)
├── http_client.py   # httpx + proxies + User-Agent + tetos de tamanho
└── static/          # dashboard (HTML/CSS/JS vanilla): app.js (dados), inicio.js e cena.js (abertura), efeitos.js (luz e inclinação)
docker-compose.yml   # 9 serviços
iniciar.bat          # sobe a stack + abre o painel (1ª vez: .env com senhas novas)
parar.bat            # desliga (dados mantidos)
ferramentas/         # explorador de arquivos do servidor, criação do .env, mapa da abertura do painel
testsite/            # fixture p/ teste E2E local
```

## Teste E2E local

```bash
cd testsite && python -m http.server 8899   # terminal 1
# no .env: DESTINOS_PERMITIDOS=host.docker.internal (destino interno, bloqueado por padrão) e docker compose up -d
# painel: cadastrar TESTE → http://host.docker.internal:8899/index.html, disparar
# esperado: 2 URLs → 1 objeto físico (dedup por hash)
```

Baseado nos blueprints `arquitetura-scraping.md` (event-driven) e `arquitetura-scraping1.md` (SDD/Celery).
