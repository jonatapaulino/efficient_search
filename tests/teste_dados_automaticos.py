"""Atualizacao automatica dos dados abertos escolhida no painel."""
import os
from datetime import datetime, timezone

from app import auto_dados, tasks
from app.database import SessionLocal, init_db
from app.models import ColetaFila

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


auto_dados.CAMINHO = os.path.join(os.environ["ARQUIVOS_DIR"], ".auto", "dados.json")
VALIDOS = {"despesas", "receitas", "bens_moveis", "bens_imoveis", "diarias"}


def utc(d, h, m=0):  # horario de Belem (UTC-3) -> UTC
    return datetime(2026, 12, d, h + 3, m, tzinfo=timezone.utc)


# --- salvar/validar ---
try:
    auto_dados.salvar({"ativa": True}, VALIDOS)
    check(False, "ativar sem marcar nada deveria dar erro")
except ValueError:
    check(True, "ativar sem marcar nenhum dado e recusado")
try:
    auto_dados.salvar({"datasets": ["nao_existe"]}, VALIDOS)
    check(False, "dado desconhecido deveria dar erro")
except ValueError:
    check(True, "dado desconhecido e recusado")
try:
    auto_dados.salvar({"hora": "25:00"}, VALIDOS)
    check(False, "hora invalida deveria dar erro")
except ValueError:
    check(True, "hora invalida e recusada")
cfg = auto_dados.salvar({"datasets": ["despesas", "receitas", "despesas"], "frequencia": "mensal", "hora": "3:05", "ativa": True}, VALIDOS)
check(cfg["datasets"] == ["despesas", "receitas"] and cfg["hora"] == "03:05", "grava sem repetir e acerta a hora")

# --- quando vence ---
c = {"ativa": True, "datasets": ["despesas"], "frequencia": "mensal", "hora": "03:00", "ultima_execucao": None}
check(auto_dados.vence(c, utc(1, 3, 1)), "mensal: dia 1, depois das 03:00 vence")
check(not auto_dados.vence(c, utc(1, 2, 59)), "mensal: antes da hora nao vence")
check(not auto_dados.vence(c, utc(2, 4)), "mensal: dia 2 nao vence")
c["ultima_execucao"] = utc(1, 3, 2).astimezone(auto_dados.BRT).isoformat()
check(not auto_dados.vence(c, utc(1, 9)), "ja rodou neste horario: nao roda de novo")
c.update(frequencia="semanal", ultima_execucao=None)
check(auto_dados.vence(c, utc(7, 4)) and not auto_dados.vence(c, utc(8, 4)), "semanal: so segunda-feira (07/12/2026)")
c.update(frequencia="diaria")
check(auto_dados.vence(c, utc(9, 4)), "diaria: todo dia")
check(not auto_dados.vence({**c, "ativa": False}, utc(9, 4)), "desativada nunca vence")

# --- periodo reconferido ---
check(auto_dados.periodo("mes", utc(1, 4)) == (2026, 11, 2026, 12), "mensal: mes anterior + atual")
check(auto_dados.periodo("mes", datetime(2027, 1, 1, 12, tzinfo=timezone.utc)) == (2026, 12, 2027, 1), "mensal em janeiro volta para dezembro")
check(auto_dados.periodo("ano", utc(1, 4)) == (2026, 1, 2026, 12) and auto_dados.periodo("range", utc(1, 4)) == (2026, 1, 2026, 12), "anual/intervalo: ano corrente")
check(auto_dados.periodo("snapshot", utc(1, 4)) == (2026, 12, 2026, 12), "inventario: retrato novo")

# --- a task poe na fila, uma vez, sem duplicar ---
init_db()
auto_dados.salvar({"datasets": ["despesas", "bens_imoveis", "nao_existe_mais"], "frequencia": "diaria", "hora": "00:00", "ativa": True},
                  VALIDOS | {"nao_existe_mais"})
cfg = auto_dados.carregar()
cfg["ultima_execucao"], cfg["ultimas"] = None, {}
auto_dados._grava(cfg)
r = tasks.dispatch_dados_painel()
with SessionLocal() as s:
    itens = s.query(ColetaFila).all()
check(r == 2 and len(itens) == 2, f"2 dados na fila (o desconhecido e ignorado): {r}")
check(all(i.force for i in itens), "entra com recoletar ligado (reconfere o periodo)")
check(tasks.dispatch_dados_painel() == "nao e a hora", "segunda chamada no mesmo horario nao enfileira de novo")

# --- frequencia por dado: diarias todo dia, o resto no dia 1 ---
mix = {"ativa": True, "datasets": ["diarias", "folha"], "frequencia": "mensal", "frequencias": {"diarias": "diaria"},
       "hora": "03:00", "ultima_execucao": None, "ultimas": {}}
check(auto_dados.freq_do(mix, "diarias") == "diaria" and auto_dados.freq_do(mix, "folha") == "mensal", "cada dado usa a sua frequencia (ou a padrao)")
check(auto_dados.vencidas(mix, utc(9, 4)) == ["diaria"], "dia 9: so o diario vence")
check(auto_dados.vencidas(mix, utc(1, 4)) == ["diaria", "mensal"], "dia 1: diario e mensal vencem")
mix["ultimas"] = {"diaria": utc(1, 3, 5).astimezone(auto_dados.BRT).isoformat()}
check(auto_dados.vencidas(mix, utc(1, 9)) == ["mensal"], "o diario que ja rodou hoje nao repete; o mensal ainda vence")
check(auto_dados.vencidas({**mix, "datasets": ["folha"], "ultimas": {}}, utc(9, 4)) == [], "sem dado diario marcado, nada vence fora do dia 1")
try:
    auto_dados.salvar({"frequencias": {"diarias": "toda hora"}}, VALIDOS)
    check(False, "frequencia de dado invalida deveria dar erro")
except ValueError:
    check(True, "frequencia invalida por dado e recusada")
cfg = auto_dados.salvar({"frequencias": {"diarias": "diaria", "despesas": ""}}, VALIDOS)
check(cfg["frequencias"] == {"diarias": "diaria"}, "vazio = padrao (nao fica gravado)")
check(set(auto_dados.SUGESTAO_DIARIA) >= {"diarias", "despesas", "empenhos"}
      and not {"folha", "alepa_diarias", "tcm_diarias"} & set(auto_dados.SUGESTAO_DIARIA), "sugestao: dia a dia sim; folha e retratos nao")

# --- a task enfileira so as frequencias que vencem ---
with SessionLocal() as s:
    s.query(ColetaFila).delete()
    s.commit()
auto_dados.salvar({"datasets": ["despesas", "receitas"], "frequencia": "mensal", "frequencias": {"despesas": "diaria"},
                   "hora": "00:00", "ativa": True}, VALIDOS)
cfg = auto_dados.carregar()
cfg["ultimas"], cfg["ultima_execucao"] = {}, None
auto_dados._grava(cfg)
agora = datetime.now(timezone.utc)
hoje_dia1 = auto_dados.BRT and datetime.now(auto_dados.BRT).day == 1
r = tasks.dispatch_dados_painel()
with SessionLocal() as s:
    fila = sorted(i.dataset for i in s.query(ColetaFila).all())
check(fila == (["despesas", "receitas"] if hoje_dia1 else ["despesas"]), f"enfileirou so o que vence hoje: {fila}")

raise SystemExit(1 if falhas else 0)
