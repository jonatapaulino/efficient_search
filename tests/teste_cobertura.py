"""Relatorio de coberturas: o que foi baixado e o que nao foi (com filtros)."""
import csv
import io
from datetime import datetime, timezone

from app import routers, tasks
from app.database import SessionLocal, init_db
from app.models import ColetaFila, Documento, DownloadStatus, JobStatus, ScrapingJob

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


init_db()
S = DownloadStatus
with SessionLocal() as s:
    sec = tasks.get_or_create_transparencia(s)
    job = ScrapingJob(secretaria_id=sec.id, status=JobStatus.COMPLETED, tipo="folha", total_pdfs_encontrados=0)
    s.add(job)
    s.flush()
    agora = datetime.now(timezone.utc)

    def unidade(url, st, tam=None):
        s.add(Documento(secretaria_id=sec.id, job_id=job.id, url_origem=url, status_download=st,
                        tamanho_bytes=tam, downloaded_at=agora if st == S.SUCCESS else None))

    # folha SESPA: 2025-01 ok, 2025-02 falhou, (2025-03 nunca tentado), 2025-04 ok, 2025-05 sem dados
    unidade("transparencia://folha/2025/01/SESPA", S.SUCCESS, 1000)
    unidade("transparencia://folha/2025/02/SESPA", S.FAILED)
    unidade("transparencia://folha/2025/04/SESPA", S.SUCCESS, 500)
    unidade("transparencia://folha/2025/05/SESPA", S.SEM_DADOS)
    unidade("transparencia://folha/2025/01/SEDUC", S.SUCCESS, 200)
    unidade("transparencia://folha/2025/02/SEDUC", S.PENDING)
    # anual e snapshot
    unidade("transparencia://pncp_contratos/2023/SEDUC", S.SUCCESS, 50)
    unidade("transparencia://pncp_contratos/2025/SEDUC", S.SUCCESS, 70)
    unidade("transparencia://bens_imoveis/snapshot/SEDUC", S.SUCCESS, 10)
    # falha com motivo registrado e uma execucao da fila (para o PDF contar a historia)
    d = s.query(Documento).filter(Documento.url_origem == "transparencia://folha/2025/02/SESPA").one()
    d.erro = "Falhou depois de varias tentativas: o site nao respondeu a tempo"
    s.add(ColetaFila(dataset="folha", ano_ini=2025, mes_ini=1, ano_fim=2025, mes_fim=5, orgaos_json='["SESPA"]',
                     status="CONCLUIDA", iniciada_em=agora, concluida_em=agora))
    s.add(ColetaFila(dataset="folha", ano_ini=2025, mes_ini=1, ano_fim=2025, mes_fim=5, force=True, status="AGUARDANDO"))
    s.commit()


def rel(**kw):
    with SessionLocal() as s:
        return routers.relatorio_cobertura(s=s, **{"formato": "json", **kw})


r = rel()
g = {(x["dataset"], x["orgao"]): x for x in r["linhas"]}
sespa = g[("folha", "SESPA")]
check(sespa["com_dados"] == 2 and sespa["sem_dados"] == 1 and sespa["falharam"] == 1 and sespa["total"] == 4,
      "folha SESPA: 2 com dados, 1 sem dados, 1 falha")
check(sespa["periodos_com_falha"] == ["2025-02"], "mostra QUAL mes falhou")
check(sespa["lacunas"] == ["2025-03"] and sespa["lacunas_n"] == 1, "acha o mes que nunca foi tentado (2025-03)")
check(sespa["de"] == "2025-01" and sespa["ate"] == "2025-05" and sespa["bytes"] == 1500, "periodo coberto e tamanho somado")
check(g[("pncp_contratos", "SEDUC")]["lacunas"] == ["2024"], "dataset anual: acha o ano faltando (2024)")
check(g[("bens_imoveis", "SEDUC")]["lacunas_n"] == 0, "snapshot nao tem lacuna")
check(r["resumo"]["falharam"] == 1 and r["resumo"]["pendentes"] == 1 and r["resumo"]["com_lacunas"] == 2,
      f"resumo geral: {r['resumo']}")
check({d["slug"] for d in r["filtros"]["datasets"]} >= {"folha", "pncp_contratos", "bens_imoveis"}
      and 2025 in r["filtros"]["anos"], "devolve as opcoes dos filtros")

check({x["orgao"] for x in rel(dataset="folha")["linhas"]} == {"SESPA", "SEDUC"}, "filtro por dado")
check([x["orgao"] for x in rel(orgao="sesp")["linhas"]] == ["SESPA"], "filtro por orgao (parte do nome, sem maiuscula)")
check({x["dataset"] for x in rel(ano=2023)["linhas"]} == {"pncp_contratos"}, "filtro por ano")
check([(x["dataset"], x["orgao"]) for x in rel(situacao="FAILED")["linhas"]] == [("folha", "SESPA")], "so o que falhou")
check([(x["dataset"], x["orgao"]) for x in rel(situacao="PENDING")["linhas"]] == [("folha", "SEDUC")], "so o que esta pendente")
prob = {(x["dataset"], x["orgao"]) for x in rel(situacao="problema")["linhas"]}
check(prob == {("folha", "SESPA"), ("folha", "SEDUC"), ("pncp_contratos", "SEDUC")}, "'so com problema' = falha, pendente ou mes faltando")
check(("bens_imoveis", "SEDUC") not in prob, "o que esta completo nao entra em 'problema'")

resp = rel(formato="csv", dataset="folha")
corpo = resp.body.decode("utf-8")
check(corpo.startswith("﻿"), "CSV: comeca com BOM (abre com acento no Excel)")
linhas = list(csv.reader(io.StringIO(corpo.lstrip("﻿")), delimiter=";"))
check(linhas[0][0] == "dado" and len(linhas) == 3 and "Folha" in linhas[1][0], "CSV: cabecalho + 1 linha por orgao")

x = rel(formato="xlsx", situacao="problema")
check(x.media_type.endswith("spreadsheetml.sheet") and x.body[:2] == b"PK", "Excel: arquivo .xlsx valido")
from openpyxl import load_workbook
ws = load_workbook(io.BytesIO(x.body))["Relatório"]
check(ws.max_row == 4 and ws["A1"].value == "Dado", f"Excel: cabecalho + 3 linhas com problema (veio {ws.max_row - 1})")
pdf = rel(formato="pdf", dataset="folha")
check(pdf.media_type == "application/pdf" and pdf.body[:5] == b"%PDF-", "PDF: arquivo valido")
pdf_org = rel(formato="pdf_orgaos")
check(pdf_org.media_type == "application/pdf" and pdf_org.body[:5] == b"%PDF-", "PDF por orgao: arquivo valido")
pdf_tudo = rel(formato="pdf")
check(pdf_tudo.body[:5] == b"%PDF-" and len(pdf_tudo.body) > len(pdf.body) // 2, "PDF narrativo (falhas, sem dados, fila): gera sem erro")


print("\nFALHAS:", falhas)
raise SystemExit(1 if falhas else 0)
