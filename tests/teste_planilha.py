"""Leitor de arquivos de dados da coleta generica (modo "planilha"): CSV em
varias codificacoes/separadores/quebras de linha, .xlsx (abas, cabecalho fora
da 1a linha), .zip e .gz — e as recusas com mensagem clara (pagina HTML, PDF,
.xls antigo, arquivo corrompido). Sem rede e sem banco."""
import datetime
import gzip
import io
import zipfile

import openpyxl

from app import config, planilha

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


def le(dados: bytes, **kw) -> list[dict]:
    return list(planilha.linhas(io.BytesIO(dados), **kw))


def recusa(dados: bytes, **kw) -> str:
    try:
        le(dados, **kw)
    except planilha.ArquivoIlegivel as e:
        return str(e)
    return ""


# ---------- 1. CSV: separador, codificacao, quebras de linha ----------
esperado = [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}]
for nome, dados in (
    ("ponto e virgula", b"a;b\n1;2\n3;4\n"),
    ("virgula", b"a,b\n1,2\n3,4\n"),
    ("tab", b"a\tb\n1\t2\n3\t4\n"),
    ("barra", b"a|b\n1|2\n3|4\n"),
    ("CRLF", b"a;b\r\n1;2\r\n3;4\r\n"),
    ("CR sozinho", b"a;b\r1;2\r3;4"),
    ("sem quebra no fim", b"a;b\n1;2\n3;4"),
    ("BOM UTF-8", b"\xef\xbb\xbfa;b\n1;2\n3;4\n"),
    ("UTF-16 com BOM", "a;b\n1;2\n3;4\n".encode("utf-16")),
    ("linhas vazias no meio", b"a;b\n\n1;2\n;\n3;4\n\n"),
):
    check(le(dados) == esperado, f"CSV com {nome}")
r = le(b"a;b\n1;\x002\n" + b"3;4\n" * 30)
check(r[0] == {"a": "1", "b": "2"} and len(r) == 31, "byte NUL perdido no meio do texto e ignorado")

check(le("nome;ação\nJoão;sim\n".encode("cp1252")) == [{"nome": "João", "ação": "sim"}],
      "CSV em Windows-1252 (Latin-1): acentos certos")
check(le("nome;ação\nJoão;sim\n".encode("utf-8")) == [{"nome": "João", "ação": "sim"}], "CSV em UTF-8: acentos certos")
misto = "cidade;uf\nBelém;PA\n".encode("utf-8") + "Santarém;PA\n".encode("cp1252")
check([r["cidade"] for r in le(misto)] == ["Belém", "Santarém"], "arquivo que mistura UTF-8 e Latin-1: linha a linha")
check(le(b'a,b\r\n1,"x\ny"\r\n') == [{"a": "1", "b": "x\ny"}], "quebra de linha dentro de aspas fica no campo")
check(le(b'a;b\n"1;5";2\n') == [{"a": "1;5", "b": "2"}], "separador dentro de aspas nao divide o campo")
check(le(b"a;b;\n1;2;\n") == [{"a": "1", "b": "2"}], "separador sobrando no fim da linha nao cria coluna")
check(le(b"a;b\n1;2;3\n") == [{"a": "1", "b": "2", "coluna_3": "3"}], "celula alem do cabecalho vira coluna_N")
check(le(b"a;;a\n1;2;3\n") == [{"a": "1", "coluna_2": "2", "a_2": "3"}],
      "cabecalho vazio ou repetido ganha nome proprio")
check(le(b"") == [] and le(b"a;b\n") == [], "arquivo vazio / so cabecalho: nenhuma linha (sem erro)")
check(le(b"  a ; b \n 1 ; 2 \n") == [{"a": "1", "b": "2"}], "espacos em volta saem")

# preambulo: os nomes das colunas nao estao na 1a linha
pre = b"Relatorio X;\nEmitido em 11/12/2026;\n\ncod;nome;\n\n1;Um;\n2;Dois;\n"
check(le(pre, linha_cabecalho=4) == [{"cod": "1", "nome": "Um"}, {"cod": "2", "nome": "Dois"}],
      "linha_cabecalho=4 pula o titulo (linha vazia conta como linha)")
# quebras misturadas, como no arquivo de assentamentos do INCRA: CR CR LF = duas quebras
incra = b"TITULO;;x\r\r\nSUBTITULO\r\r\nA;B\rC;D\r\r\ncod;nome\r\nPA1;Um\r\nGrupo;\r\nMB2;Dois\r\n"
r = le(incra, linha_cabecalho=8)
check(r[0] == {"cod": "PA1", "nome": "Um"} and len(r) == 3, f"CR CR LF e CR sozinho contam como um editor conta: {r[:1]}")
check(le(b"a;b\n1;2\n", linha_cabecalho=9) == [], "linha_cabecalho depois do fim: nenhuma linha (sem erro)")
grande = b"a;b\n" + b"x" * 60_000 + b";2\n"
check(len(le(grande)[0]["a"]) == 60_000, "celula de 60 KB e lida inteira")

# pre-visualizacao de arquivo grande: o download e cortado no meio de uma linha
check(list(planilha.linhas(io.BytesIO(b"a;b\n1;2\n3;4\n5;"), incompleto=True)) == esperado,
      "CSV cortado (pre-visualizacao): a ultima linha, pela metade, fica de fora")


# ---------- 2. planilha .xlsx ----------
def xlsx(abas: dict) -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for nome, linhas_ in abas.items():
        ws = wb.create_sheet(nome)
        for ln in linhas_:
            ws.append(ln)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


X = xlsx({
    "IFDM Geral": [["COD", "UF", "valor"], [150140, "PA", 0.75], [330455, "RJ", 0.8]],
    "IFDM Saúde": [["COD", "UF", "valor"], [150140, "PA", 0.6]],
    "Notas": [["texto"], ["nada a ver"]],
})
check(le(X) == [{"COD": 150140, "UF": "PA", "valor": 0.75}, {"COD": 330455, "UF": "RJ", "valor": 0.8}],
      "xlsx sem escolher aba: le a primeira")
check(le(X, caminho="ifdm saude") == [{"COD": 150140, "UF": "PA", "valor": 0.6}],
      "aba escolhida pelo nome, sem diferenca de maiuscula/acento")
r = le(X, caminho="IFDM*")
check(len(r) == 3 and [x["aba"] for x in r] == ["IFDM Geral", "IFDM Geral", "IFDM Saúde"] and list(r[0])[0] == "aba",
      "curinga le varias abas e marca de qual veio (coluna 'aba', a primeira)")
check(len(le(X, caminho="IFDM Geral|Notas")) == 3, "lista de abas com |")
m = recusa(X, caminho="Inexistente")
check("não tem a aba" in m and "IFDM Geral" in m and "Notas" in m, f"aba inexistente: erro diz quais existem ({m})")

Y = xlsx({"dados": [["Ministério"], [None], ["ano", "data", "hora", "num", "vazio"],
                    [2025.0, datetime.datetime(2026, 12, 14), datetime.datetime(2026, 12, 14, 8, 30), 1.5, None],
                    [None, None, None, None, None],
                    ["Observação: fim"]]})
r = le(Y, linha_cabecalho=3)
check(r[0] == {"ano": 2025, "data": "2026-12-14", "hora": "2026-12-14 08:30:00", "num": 1.5, "vazio": ""},
      f"xlsx: cabecalho na 3a linha, 2025.0 vira 2025, data em ISO, vazio vira '' ({r[0]})")
check(len(r) == 2 and r[1]["ano"] == "Observação: fim", "linha vazia some; rodape continua (o filtro da coleta tira)")


def com_dimensao_errada(dados: bytes) -> bytes:
    """Ha planilhas oficiais que declaram a area como "A1": sem cuidado, o
    leitor em fluxo para na 1a celula."""
    ent, sai = zipfile.ZipFile(io.BytesIO(dados)), io.BytesIO()
    with zipfile.ZipFile(sai, "w", zipfile.ZIP_DEFLATED) as z:
        for item in ent.infolist():
            conteudo = ent.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                import re
                conteudo, n = re.subn(rb'<dimension ref="[^"]+"', b'<dimension ref="A1"', conteudo)
                assert n == 1
            z.writestr(item, conteudo)
    return sai.getvalue()


Z = com_dimensao_errada(xlsx({"d": [["a", "b"], [1, 2], [3, 4]]}))
check(le(Z) == [{"a": 1, "b": 2}, {"a": 3, "b": 4}], "xlsx com a area declarada errada (A1): le tudo assim mesmo")
antes = planilha.XLSX_FIXO_MAX
planilha.XLSX_FIXO_MAX = 100
m = recusa(X)
planilha.XLSX_FIXO_MAX = antes
check("textos e estilos" in m and "modo \"arquivo\"" in m, f"xlsx com textos demais para a memoria: recusado antes de abrir ({m[:80]})")


# ---------- 3. .zip e .gz ----------
def zipa(arquivos: dict) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for nome, conteudo in arquivos.items():
            z.writestr(nome, conteudo)
    return out.getvalue()


ZP = zipa({"LEIAME.txt": b"oi", "pasta/dados_2025.csv": b"a;b\n1;2\n3;4\n", "pequeno.csv": b"x\n1\n",
           "__MACOSX/._dados_2025.csv": b"lixo;lixo\n1;2\n3;4\n5;6\n7;8\n", "mapa.shp": b"\x00\x01" * 500})
check(le(ZP) == esperado, "zip sem escolher: le o maior arquivo de dados (ignora __MACOSX, .shp e o resto)")
check(le(ZP, caminho="pequeno.csv") == [{"x": "1"}], "zip: arquivo escolhido pelo nome")
check(le(ZP, caminho="dados_2025.csv") == esperado, "zip: nome sem a pasta tambem serve")
r = le(ZP, caminho="*.csv")
check(len(r) == 3 and {x["arquivo"] for x in r} == {"dados_2025.csv", "pequeno.csv"},
      "zip com curinga: junta os arquivos e marca de qual veio (coluna 'arquivo')")
m = recusa(ZP, caminho="nao_tem.csv")
check("não tem o arquivo" in m and "pequeno.csv" in m, f"zip: arquivo inexistente diz o que ha dentro ({m})")
m = recusa(zipa({"a.shp": b"x", "a.dbf": b"y"}))
check("não tem .csv nem .xlsx" in m and "modo \"arquivo\"" in m, f"zip sem dados: sugere guardar inteiro ({m})")
ZX = zipa({"planilha.xlsx": X})
check(len(le(ZX)) == 2, "xlsx dentro de zip: le a primeira aba")
check(le(ZX, caminho="planilha.xlsx!IFDM Saúde") == [{"COD": 150140, "UF": "PA", "valor": 0.6}],
      "xlsx dentro de zip: 'arquivo!aba' escolhe a aba")
antes = config.DESCOMPACTADO_MAX_BYTES
config.DESCOMPACTADO_MAX_BYTES = 5
m = recusa(ZP)
config.DESCOMPACTADO_MAX_BYTES = antes
check("acima do limite" in m and "DESCOMPACTADO_MAX_BYTES" in m, f"zip: arquivo maior que o teto descompactado e recusado ({m})")
antes = config.ARQUIVO_MAX_BYTES
config.ARQUIVO_MAX_BYTES = 100
m = recusa(ZX)
ok_csv = le(ZP) == esperado
config.ARQUIVO_MAX_BYTES = antes
check("ARQUIVO_MAX_BYTES" in m and "planilha" in m, f"planilha grande dentro de .zip (iria para o disco): recusada ({m[:90]})")
check(ok_csv, "o mesmo teto nao vale para CSV dentro de .zip, que e lido em fluxo")
check(le(gzip.compress(b"a;b\n1;2\n3;4\n")) == esperado, "csv compactado em .gz")
m = recusa(gzip.compress(b"a;b\n1;2\n3;4\n" * 200)[:-12])
check("corrompido" in m or "incompleto" in m, f".gz cortado: erro claro ({m})")

# ---------- 4. o que nao e arquivo de dados: recusa com o motivo ----------
for nome, dados, trecho in (
    ("pagina HTML", b"<!DOCTYPE html><html><body>Erro</body></html>", "página (HTML)"),
    ("HTML depois de espacos", b"\n\n  <html><head>", "página (HTML)"),
    ("JSON", b'{"dados": []}', "JSON"),
    ("XML", b'<?xml version="1.0"?><a/>', "XML"),
    ("PDF", b"%PDF-1.7\n%...", "PDF"),
    (".xls antigo", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600, ".xls"),
    ("binario qualquer", bytes(range(256)) * 20, "formato não reconhecido"),
    ("zip quebrado", b"PK\x03\x04" + b"lixo" * 50, "corrompido"),
    (".ods", zipa({"mimetype": b"application/vnd.oasis.opendocument.spreadsheet", "content.xml": b"<a/>"}), ".ods"),
    (".docx", zipa({"word/document.xml": b"<a/>"}), "documento do Office"),
):
    m = recusa(dados)
    check(trecho in m, f"recusa {nome}: {m[:90]}")
m = recusa(X[: len(X) // 2], incompleto=True)
check("grande demais para a pré-visualização" in m, f"xlsx cortado na pre-visualizacao: mensagem propria ({m})")
m = recusa(X, incompleto=True)
check("grande demais para a pré-visualização" in m, "planilha inteira mas marcada como cortada: nao arrisca ler pela metade")

# ---------- 5. pre-visualizacao de arquivo compactado maior que o teto: so veio o comeco ----------
import random

random.seed(7)
CSV_GRANDE = b"cod;nome;valor\n" + b"".join(b"%d;linha %d;%d\n" % (i, i, random.getrandbits(60)) for i in range(60_000))


def previa(dados: bytes, **kw):
    notas: list = []
    return list(planilha.linhas(io.BytesIO(dados), incompleto=True, notas=notas, **kw)), notas


def cortado(arquivos: dict, fracao: float = 0.5, nivel=zipfile.ZIP_DEFLATED, destino=None) -> bytes:
    out = destino or io.BytesIO()
    with zipfile.ZipFile(out, "w", nivel) as z:
        for nome, conteudo in arquivos.items():
            z.writestr(nome, conteudo)
    dados = (out.b if destino else out).getvalue()
    return dados[: int(len(dados) * fracao)]


r, notas = previa(cortado({"dados/vacinas_2026.csv": CSV_GRANDE}))
check(10_000 < len(r) < 60_000 and r[0] == {"cod": "0", "nome": "linha 0", "valor": r[0]["valor"]} and r[-1]["nome"] == f"linha {len(r) - 1}",
      f".zip cortado: le o comeco do CSV de dentro, sem linha pela metade ({len(r)} linhas)")
check(len(notas) == 1 and "'vacinas_2026.csv'" in notas[0] and "começo" in notas[0], f"e diz o que leu: {notas}")
r, notas = previa(cortado({"LEIAME.pdf": b"%PDF-1.4 " + b"x" * 5000, "__MACOSX/._a.csv": b"lixo", "a.csv": CSV_GRANDE}))
check(len(r) > 10_000 and "'a.csv'" in notas[0], f".zip cortado: pula o que nao e arquivo de dados ({len(r)} linhas)")
r, notas = previa(cortado({"pequeno.csv": b"x;y\n1;2\n", "grande.csv": CSV_GRANDE}), caminho="grande.csv")
check(len(r) > 10_000 and list(r[0]) == ["cod", "nome", "valor"] and "'grande.csv'" in notas[0],
      ".zip cortado: respeita o arquivo escolhido")
r, notas = previa(cortado({"a.csv": CSV_GRANDE}, nivel=zipfile.ZIP_STORED))
check(len(r) > 10_000, f".zip cortado sem compactacao: le do mesmo jeito ({len(r)} linhas)")


class _SoEscrita:  # sem seek/tell: o zipfile grava os tamanhos DEPOIS dos dados (como quem gera o .zip em fluxo)
    def __init__(self):
        self.b = io.BytesIO()

    def write(self, d):
        return self.b.write(d)

    def flush(self):
        pass


r, notas = previa(cortado({"nota.txt.bak": b"nada " * 3000, "a.csv": CSV_GRANDE}, destino=_SoEscrita()))
check(len(r) > 10_000 and "'a.csv'" in notas[0], f".zip gerado em fluxo (tamanho depois dos dados): le tambem ({len(r)} linhas)")
m = recusa(cortado({"mapa.shp": random.randbytes(200_000), "a.csv": CSV_GRANDE}, fracao=0.05, nivel=zipfile.ZIP_STORED), incompleto=True)
check("grande demais para a pré-visualização" in m, "o arquivo de dados comeca depois do trecho baixado: mensagem de sempre")
m = recusa(cortado({"a.xlsx": X, "b.bin": random.randbytes(50_000)}, nivel=zipfile.ZIP_STORED), incompleto=True)
check("grande demais para a pré-visualização" in m, "planilha .xlsx dentro de .zip cortado: precisa do arquivo inteiro")
gz = gzip.compress(CSV_GRANDE)
r, notas = previa(gz[: len(gz) // 2])
check(10_000 < len(r) < 60_000 and r[0]["cod"] == "0", f".gz cortado: le o comeco ({len(r)} linhas)")
antes = planilha.PREVIA_DESCOMPACTADA_MAX
planilha.PREVIA_DESCOMPACTADA_MAX = 100_000
r, notas = previa(cortado({"a.csv": b"a;b\n" + b"1;2\n" * 5_000_000}, fracao=0.9))
planilha.PREVIA_DESCOMPACTADA_MAX = antes
check(20_000 < len(r) < 26_000, f"arquivo que descompacta para muito mais: para no teto da pre-visualizacao ({len(r)} linhas)")
m = recusa(b"PK\x03\x04" + b"\x14\x00\x00\x00\x08\x00" + b"\x00" * 16 + b"\x05\x00\x00\x00a.csv" + b"\xff" * 300, incompleto=True)
check("corrompido" in m, f".zip cortado com dados invalidos: erro claro ({m})")

raise SystemExit(1 if falhas else 0)
