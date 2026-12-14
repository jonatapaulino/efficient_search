"""Bases publicas ja conferidas para a coleta generica (painel: "base pronta").

Cada entrada foi testada contra o site de verdade na data em ``CONFERIDO_EM``.
- situacao ``automatica``: tem ``config`` (os campos de ColetaConfig) — o
  painel preenche o formulario e basta Testar/Salvar;
- ``pesada``: tambem tem ``config``, mas baixa arquivos grandes — ler ``obs``
  antes de usar;
- ``manual``: nao ha via automatica dentro das regras (login, CAPTCHA,
  verificacao contra robos, painel sem exportacao) — ``motivo`` diz por que e
  ``como_obter``, o caminho que existe.

Entram canais feitos para maquinas — API, dados abertos, servico de mapas
(WFS/ArcGIS), arquivo publicado — e paginas publicas com tabela. Nada daqui
contorna bloqueio de site (403, CAPTCHA, login). Onde o endereco nao e uma API
documentada (hoje, so o SIOPE), o texto da base avisa.

Os textos aparecem no painel: levam acento."""
from app import coleta

CONFERIDO_EM = "14/12/2026"

_SICAR = (
    "https://geoserver.car.gov.br/geoserver/sicar/wfs?service=WFS&version=2.0.0&request=GetFeature"
    "&typeNames=sicar:sicar_imoveis_pa&outputFormat=application/json"
    "&propertyName=cod_imovel,status_imovel,dat_criacao,data_atualizacao,area,condicao,uf,municipio,"
    "cod_municipio_ibge,m_fiscal,tipo_imovel"
    "&CQL_FILTER=cod_municipio_ibge%3D{mun}&sortBy=cod_imovel&count=10000&startIndex={offset}"
)
_SIGEF = (
    "https://geoportal.incra.gov.br/geoserver/ows?service=WFS&version=2.0.0&request=GetFeature"
    "&typeNames=geonode:sigef_geo&outputFormat=application/json"
    "&propertyName=parcela_codigo,codigo_imovel,nome_area,status,situacao_informada,natureza,area_hectares,"
    "municipio_id,uf_id,data_submissao,data_aprovacao,registro_cns,registro_matricula,data_registro,tipo_envio"
    "&CQL_FILTER=uf_id%3D15&sortBy=parcela_codigo&count=5000&startIndex={offset}"
)
_EMBARGOS = (
    "https://pamgia.ibama.gov.br/server/rest/services/01_Publicacoes_Bases/adm_embargos_ibama_a/FeatureServer/0/query"
    "?where=uf%3D%27PA%27&outFields=*&returnGeometry=false&orderByFields=objectid"
    "&resultOffset={offset}&resultRecordCount=2000&f=json"
)
_COMEX = ('{"flow":"{fluxo}","monthDetail":false,"period":{"from":"{ano}-01","to":"{ano}-12"},'
          '"filters":[{"filter":"state","values":[15]}],"details":["city"],"metrics":["metricFOB","metricKG"]}')

BASES: list[dict] = [
    {
        "id": "comex-stat", "sigla": "COMEX", "situacao": "automatica",
        "nome": "Comex Stat — exportações e importações por município", "orgao": "MDIC",
        "obs": "API oficial do Comex Stat (o endereço antigo, de certificado vencido, deixou de ser o oficial). "
               "Valor FOB em US$ e peso em kg de cada município do Pará, por ano e por fluxo. "
               "Para vários anos: ano = 2018..2025.",
        "config": {"url": "https://api-comexstat.mdic.gov.br/cities?language=pt", "modo": "json",
                   "caminho": "data.list", "corpo": _COMEX, "variaveis": "fluxo = export, import\nano = 2025"},
    },
    {
        "id": "ibama-embargos", "sigla": "IBAMA-EMB", "situacao": "automatica",
        "nome": "IBAMA — áreas embargadas no Pará", "orgao": "IBAMA",
        "obs": "Serviço público de mapas do IBAMA (ArcGIS), 2.000 registros por pedido, sem a geometria. "
               "As datas vêm em milissegundos desde 1970. Traz nome e CPF/CNPJ do embargado, como o IBAMA publica.",
        "config": {"url": _EMBARGOS, "modo": "json", "caminho": "features.*.attributes",
                   "passo": 2000, "max_paginas": 40},
    },
    {
        "id": "ibama-asv", "sigla": "IBAMA-ASV", "situacao": "automatica",
        "nome": "IBAMA — autorizações de supressão de vegetação (SINAFLOR)", "orgao": "IBAMA",
        "obs": "Arquivo do portal de dados abertos do IBAMA: um .zip com o CSV do país inteiro; o filtro deixa "
               "só o Pará. Traz nome e CPF/CNPJ do detentor, como o IBAMA publica.",
        "config": {"url": "https://dadosabertos.ibama.gov.br/dados/SINAFLOR/AutSuprVegetacao/"
                          "autorizacoesSupressaoVegetacao_csv.zip",
                   "modo": "planilha", "filtro": "UF = PA"},
    },
    {
        "id": "siope", "sigla": "SIOPE", "situacao": "automatica",
        "nome": "SIOPE — indicadores legais da educação por município", "orgao": "FNDE",
        "obs": "Atenção: usa o endereço que alimenta o painel público do FNDE, porque a API de dados abertos do "
               "SIOPE está fora do ar (erro 500). Não é uma API documentada e pode mudar sem aviso. "
               "Indicadores 1.1 a 1.5; numPeri=6 é o 6º bimestre (fechamento do ano).",
        "config": {"url": "https://www.fnde.gov.br/siope/relatorioGerencialMapa.do?metodo=indicadorLegal"
                          "&coEsferaAdm=2&numAno={ano}&numPeri=6&codExib={ind}&codUf=15",
                   "modo": "json", "caminho": "content", "variaveis": "ind = 1.1, 1.2, 1.3, 1.4, 1.5\nano = 2025"},
    },
    {
        "id": "siops", "sigla": "SIOPS", "situacao": "automatica",
        "nome": "SIOPS — indicadores da saúde por município", "orgao": "Ministério da Saúde",
        "obs": "API de consulta pública do SIOPS: um pedido por município (144). O 2 no fim do endereço é o "
               "6º bimestre (fechamento do ano); os outros são 12 = 1º, 14 = 2º, 1 = 3º, 18 = 4º e 20 = 5º. "
               "Município que ainda não homologou o período fica de fora, com aviso. "
               "Para vários anos: ano = 2020..2025.",
        "config": {"url": "https://siops-consulta-publica-api.saude.gov.br/v1/indicador/municipal/{mun}/{ano}/2",
                   "modo": "json", "variaveis": "mun = municipios-pa-6\nano = 2025"},
    },
    {
        "id": "clp-estados", "sigla": "CLP-UF", "situacao": "automatica",
        "nome": "CLP — Ranking de Competitividade dos Estados (Pará)", "orgao": "CLP",
        "obs": "O site do CLP recusa acesso automático; esta é a cópia publicada no portal de dados abertos de "
               "Alagoas, com os indicadores do Pará de 2015 em diante. O ranking dos municípios não tem via "
               "automática (ver \"CLP — Ranking dos Municípios\").",
        "config": {"url": "https://dados.al.gov.br/catalogo/api/3/action/datastore_search"
                          "?resource_id=b2ca2df9-6c66-4e7d-81ef-084a9c033c8c"
                          "&filters=%7B%22Sigla_uf%22%3A%22PA%22%7D&limit=5000",
                   "modo": "json", "caminho": "result.records"},
    },
    {
        "id": "sis-ibge", "sigla": "SIS-IBGE", "situacao": "automatica",
        "nome": "IBGE — Síntese de Indicadores Sociais (pelo SIDRA)", "orgao": "IBGE",
        "obs": "O site da SIS recusa acesso automático; os mesmos números estão na API do SIDRA. Esta receita "
               "traz a tabela 7435 (índice de Gini do rendimento domiciliar per capita) para o Pará — a SIS não "
               "tem recorte por município. Outras tabelas: troque o número depois de /t/ e o da variável depois "
               "de /v/. Nas colunas, V é o valor e D3N o ano.",
        "config": {"url": "https://apisidra.ibge.gov.br/values/t/7435/n3/15/v/10681/p/all/h/n", "modo": "json"},
    },
    {
        "id": "incra-assentamentos", "sigla": "INCRA-PA", "situacao": "automatica",
        "nome": "INCRA — projetos de assentamento no Pará", "orgao": "INCRA",
        "obs": "Relação de projetos de reforma agrária (SIPRA), arquivo CSV do país inteiro publicado no gov.br. "
               "O filtro deixa as três superintendências do Pará: códigos que começam com PA (Belém), "
               "MB (Marabá), SM (Santarém) e AT (Altamira).",
        "config": {"url": "https://www.gov.br/incra/pt-br/assuntos/reforma-agraria/assentamentosgeral.csv/"
                          "@@download/file",
                   "modo": "planilha", "linha_cabecalho": 9, "filtro": "CÓDIGO DO PROJETO ^= PA|MB|SM|AT"},
    },
    {
        "id": "incra-sigef", "sigla": "SIGEF-PA", "situacao": "automatica",
        "nome": "INCRA — parcelas do SIGEF no Pará", "orgao": "INCRA",
        "obs": "Serviço WFS público do INCRA, sem a geometria: cerca de 156 mil parcelas, 5.000 por pedido "
               "(a coleta leva alguns minutos).",
        "config": {"url": _SIGEF, "modo": "json", "caminho": "features.*.properties",
                   "passo": 5000, "max_paginas": 100},
    },
    {
        "id": "sicar", "sigla": "SICAR-PA", "situacao": "automatica",
        "nome": "SICAR — imóveis do CAR no Pará", "orgao": "Serviço Florestal Brasileiro",
        "obs": "Serviço WFS público do SICAR (a página de downloads do CAR pede CAPTCHA; este serviço não). "
               "Um pedido por município, até 10.000 imóveis por vez, sem a geometria — são centenas de milhares "
               "de linhas e a coleta leva de 10 a 20 minutos. O servidor só aceita uma forma antiga de conexão "
               "segura; o coletor trata disso sozinho, com o certificado conferido.",
        "config": {"url": _SICAR, "modo": "json", "caminho": "features.*.properties",
                   "passo": 10000, "max_paginas": 30, "variaveis": "mun = municipios-pa"},
    },
    {
        "id": "regulariza-para", "sigla": "REGULARIZA", "situacao": "automatica",
        "nome": "Regulariza Pará — análise do CAR por município", "orgao": "SEMAS/PA",
        "obs": "Tabela do diagnóstico de análise do CAR, por município e por ano. É o substituto do Painel de "
               "Regularização Ambiental, que é um Power BI sem arquivo para baixar.",
        "config": {"url": "https://sistemas.semas.pa.gov.br/analisecar/diagnostico_de_analise.php",
                   "modo": "tabela_html"},
    },
    {
        "id": "ldi-sem-car", "sigla": "LDI", "situacao": "automatica",
        "nome": "LDI — desmatamento ilegal, áreas sem CAR", "orgao": "SEMAS/PA",
        "obs": "Lista de Desmatamento Ilegal do Pará, arquivo CSV com os nomes das colunas na 4ª linha. "
               "Uma linha do arquivo original tem um ponto e vírgula a mais e sai com uma coluna extra.",
        "config": {"url": "https://monitoramento.semas.pa.gov.br/ldi/regioesdesmatamento/downloadcsvfile",
                   "modo": "planilha", "linha_cabecalho": 4},
    },
    {
        "id": "ldi-com-car", "sigla": "LDI-CAR", "situacao": "automatica",
        "nome": "LDI — desmatamento ilegal, áreas com CAR", "orgao": "SEMAS/PA",
        "obs": "Arquivo CSV de 13 MB. Traz razão social e CPF/CNPJ dos proprietários, como a SEMAS publica. "
               "Linhas com mais de um proprietário saem com colunas extras: o arquivo original não protege o "
               "ponto e vírgula dentro do campo.",
        "config": {"url": "https://monitoramento.semas.pa.gov.br/ldi/regioesdesmatamento/downloadcsvareasfile",
                   "modo": "planilha", "linha_cabecalho": 4},
    },
    {
        "id": "ips-brasil", "sigla": "IPS", "situacao": "automatica",
        "nome": "IPS Brasil — Índice de Progresso Social dos municípios do Pará", "orgao": "IPS Brasil",
        "obs": "Exportação oficial do site, já com os 144 municípios do Pará e 78 colunas. Não traz o código "
               "do IBGE: o cruzamento com outras bases é pelo nome do município.",
        "config": {"url": "https://ipsbrasil.org.br/explore/data/export?state_ids%5B%5D=15", "modo": "planilha"},
    },
    {
        "id": "ifdm", "sigla": "IFDM", "situacao": "automatica",
        "nome": "IFDM — Índice Firjan de Desenvolvimento Municipal", "orgao": "Firjan",
        "obs": "Série histórica 2013–2023. As quatro abas (geral, educação, saúde, emprego e renda) viram uma "
               "tabela só, com a coluna \"aba\". O endereço é o da edição atual e muda quando sair a próxima.",
        "config": {"url": "https://portal.firjan.com.br/data/files/09/42/7A/34/0EFA6910734FAA69D8284EA8/"
                          "Serie-Historica-IFDM-2013-a-2023.xlsx",
                   "modo": "planilha", "caminho": "IFDM*", "filtro": "SIGLA_UF = PA"},
    },
    {
        "id": "crianca-alfabetizada", "sigla": "ALFABETIZA", "situacao": "automatica",
        "nome": "Criança Alfabetizada — resultados e metas por município", "orgao": "INEP",
        "obs": "Planilha da edição 2025, com os nomes das colunas na 2ª linha. O nome do arquivo muda a cada "
               "edição: na próxima, troque o endereço pelo link novo da página de resultados do INEP. "
               "O site do INEP não manda o certificado completo; o coletor busca o que falta e confere.",
        "config": {"url": "https://download.inep.gov.br/avaliacao_da_alfabetizacao/resultados/"
                          "resultados_e_metas_municipios_2025_3.xlsx",
                   "modo": "planilha", "linha_cabecalho": 2, "filtro": "SG_UF = PA"},
    },
    {
        "id": "atlas-violencia", "sigla": "ATLAS", "situacao": "automatica",
        "nome": "Atlas da Violência — homicídios por município", "orgao": "IPEA",
        "obs": "API do Atlas: série 328 = número de homicídios e série 20 = taxa por 100 mil habitantes, de "
               "2000 em diante. Os 144 municípios vão num pedido só por série (o servidor do IPEA corta quem "
               "faz muitos pedidos seguidos). Outras séries: acrescente o número em \"serie\".",
        "config": {"url": "https://www.ipea.gov.br/dados-api/series-values/{serie}/4/{todos-municipios-pa-6}",
                   "modo": "json", "variaveis": "serie = 328, 20"},
    },
    {
        "id": "vacinacao-doses", "sigla": "VACINACAO", "situacao": "pesada",
        "nome": "Vacinação — doses aplicadas (microdados do PNI)", "orgao": "Ministério da Saúde",
        "obs": "Dados abertos do Ministério da Saúde: um .zip por mês com o país inteiro (de 0,8 a 2 GB cada); "
               "o filtro guarda só os registros de estabelecimentos do Pará. Para os meses acima de 1 GB, "
               "aumente antes ARQUIVO_MAX_BYTES no .env (3221225472 = 3 GB). É um registro por dose, com dados "
               "do paciente sem identificação (sexo, raça/cor, CEP, idade). Comece testando um mês só.",
        "config": {"url": "https://s3.sa-east-1.amazonaws.com/ckan.saude.gov.br/PNI/csv/"
                          "vacinacao_{mes}_{ano}_csv.zip",
                   "modo": "planilha", "filtro": "sg_uf_estabelecimento = PA",
                   "variaveis": "mes = dez\nano = 2026"},
    },
    {
        "id": "vacinacao-cobertura", "situacao": "manual",
        "nome": "Vacinação — cobertura vacinal por município", "orgao": "Ministério da Saúde",
        "motivo": "De 2023 em diante a cobertura só aparece num painel interativo, sem arquivo nem API. "
                  "Até 2022 está no TABNET, que exige montar a consulta e depois baixar o resultado "
                  "(duas etapas, que a coleta genérica não faz).",
        "como_obter": "Até 2022: tabular no TABNET do DATASUS (Imunizações → Coberturas) e exportar o CSV. "
                      "De 2023 em diante: usar a base \"Vacinação — doses aplicadas\" e calcular a cobertura "
                      "com a população-alvo.",
    },
    {
        "id": "cadunico", "situacao": "manual",
        "nome": "CadÚnico — famílias e pessoas por município", "orgao": "MDS",
        "motivo": "O serviço de dados do MDS que respondia por município está em manutenção (redireciona para "
                  "um aviso) e o tabulador novo do CECAD pede CAPTCHA.",
        "como_obter": "Tabular no CECAD com uma pessoa resolvendo o CAPTCHA, ou pedir o recorte ao MDS ou à "
                      "assistência social do estado. Quando o serviço do MDS voltar, a consulta por município "
                      "pode ser cadastrada aqui como API em JSON.",
    },
    {
        "id": "clp-municipios", "situacao": "manual",
        "nome": "CLP — Ranking de Competitividade dos Municípios", "orgao": "CLP",
        "motivo": "A planilha só é liberada depois de um formulário com dados pessoais, e o site recusa "
                  "acesso automático.",
        "como_obter": "Preencher o formulário no site do ranking e guardar a planilha recebida, ou pedir ao "
                      "CLP o arquivo (ou autorização para a coleta automática).",
    },
    {
        "id": "radar-transparencia", "situacao": "manual",
        "nome": "Radar da Transparência Pública", "orgao": "Atricon",
        "motivo": "As páginas de dados ficam atrás de uma verificação contra robôs (erro 403 para programas).",
        "como_obter": "Exportar pelo próprio site num navegador, ou pedir os dados à Atricon ou ao TCE-PA.",
    },
    {
        "id": "cnt-rodovias", "situacao": "manual",
        "nome": "Pesquisa CNT de Rodovias", "orgao": "CNT",
        "motivo": "Os dados e os documentos da pesquisa ficam numa área com login.",
        "como_obter": "Baixar com uma conta no site da CNT, ou pedir à CNT o arquivo (ou autorização para a "
                      "coleta automática).",
    },
    {
        "id": "painel-regularizacao", "situacao": "manual",
        "nome": "Painel de Regularização Ambiental (Power BI)", "orgao": "SEMAS/PA",
        "motivo": "É um painel do Power BI: não há arquivo nem API para baixar.",
        "como_obter": "Usar a base \"Regulariza Pará — análise do CAR por município\", que traz os números "
                      "por município em tabela.",
    },
]


def lista() -> list[dict]:
    """O catalogo para o painel. As configuracoes saem completas (com os
    padroes de ColetaConfig), prontas para preencher o formulario."""
    out = []
    for base in BASES:
        item = {"conferido_em": CONFERIDO_EM, **base}
        if "config" in base:
            item["config"] = coleta.ColetaConfig(**base["config"]).model_dump()
        out.append(item)
    return out
