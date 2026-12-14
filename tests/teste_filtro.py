"""Filtro de PDFs do crawl (expressao regular escrita no painel): mesmo
resultado de antes nos filtros normais, e uma expressao lenta nao trava mais
o worker nem e aceita ao salvar."""
import time

from pydantic import ValidationError

from app import tasks
from app.schemas import SecretariaIn, _check_filtro

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


# ---------- comportamento de sempre ----------
check(tasks._pdf_allow("https://s.pa.gov.br/2024/Edital_PE_12.pdf"), "padrao (CRAWL_PDF_ALLOW): edital entra")
check(not tasks._pdf_allow("https://s.pa.gov.br/fotos/evento.pdf"), "padrao: o que nao e financeiro fica de fora")
check(tasks._pdf_allow("https://s.pa.gov.br/CONV%C3%8ANIO_01.pdf"), "padrao: nome com acento codificado (unquote) e maiusculas")
check(tasks._pdf_allow("https://s.pa.gov.br/qualquer.pdf", ""), "filtro vazio = todos os PDFs")
check(tasks._pdf_allow("https://s.pa.gov.br/ata-03.pdf", r"ata-\d+") and not tasks._pdf_allow("https://s.pa.gov.br/x.pdf", r"ata-\d+"),
      "filtro da fonte vale no lugar do padrao")

# ---------- expressao lenta: tempo maximo por link ----------
url_longa = "https://s.pa.gov.br/" + "a" * 5000 + "!.pdf"
t = time.monotonic()
r1 = tasks._pdf_allow(url_longa, r"(\w|\w\w)+$")
r2 = tasks._pdf_allow(url_longa, r"(\w|\w\w)+$")
gasto = time.monotonic() - t
check(r1 is False and r2 is False and gasto < 3 * tasks.FILTRO_TIMEOUT_S + 1,
      f"filtro lento: o link nao entra e a conferencia para no tempo maximo ({gasto:.2f} s para 2 links)")
check(r"(\w|\w\w)+$" in tasks._FILTROS_LENTOS, "filtro lento: aviso no log (uma vez)")

# ---------- ao salvar a fonte ----------
check(_check_filtro(None) is None and _check_filtro(" * ") == "" and _check_filtro(" edital|ata ") == "edital|ata",
      "salvar: padrao, todos e expressao normal")
for ruim, motivo in [("edital(", "invalido"), (r"(\w|\w\w)+$", "lento")]:
    try:
        _check_filtro(ruim)
        ok = False
    except ValueError as exc:
        ok = motivo in str(exc)
    check(ok, f"salvar: {ruim!r} recusado ({motivo})")
try:
    SecretariaIn(sigla="X", url_base="https://x.pa.gov.br/", pdf_filtro=r"(\w|\w\w)+$")
    ok = False
except ValidationError as exc:
    ok = "lento" in str(exc)
check(ok, "salvar pelo painel/API: filtro lento volta como erro de validacao")

raise SystemExit(1 if falhas else 0)
