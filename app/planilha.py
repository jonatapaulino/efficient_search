"""Le as linhas de um arquivo de dados baixado por URL (modo "planilha" da coleta).

Entende, pelo conteudo (o nome e o cabecalho HTTP costumam mentir):
- CSV/TSV com separador ; , tab ou |, em UTF-8 (com ou sem BOM), UTF-16 com
  BOM ou Latin-1/Windows-1252;
- planilha .xlsx;
- qualquer um dos dois dentro de um .zip, e CSV dentro de um .gz.

Tudo em fluxo: um CSV de 1 GB nao vai para a memoria.

`caminho` escolhe o que ler quando ha mais de uma opcao:
- .xlsx: a aba (vazio = a primeira). Aceita curingas e varias opcoes separadas
  por "|" ("IFDM*", "2023|2021"); lendo mais de uma, as linhas ganham a coluna
  "aba";
- .zip: o arquivo dentro dele (vazio = o maior arquivo de dados). Para escolher
  tambem a aba de um .xlsx zipado: "arquivo.xlsx!Aba".

`linha_cabecalho`: em que linha estao os nomes das colunas (as anteriores sao
titulo/preambulo e ficam de fora). Num CSV conta como um editor de texto conta:
toda quebra (CR LF, LF ou CR sozinho) abre uma linha, vazia ou nao."""
import csv
import fnmatch
import gzip
import io
import itertools
import re
import shutil
import struct
import tempfile
import unicodedata
import zipfile
import zlib
from datetime import date, datetime, time
from typing import IO, Iterable, Iterator

from app import config

# ha bases com celula de dezenas de KB (ex.: lista de proprietarios numa linha)
CELULA_MAX = 32 * 1024 * 1024
csv.field_size_limit(CELULA_MAX)

_EXT_DADOS = (".csv", ".txt", ".tsv", ".tab", ".xlsx", ".xlsm")
_EXT_PLANILHA = (".xlsx", ".xlsm")
# pre-visualizacao de arquivo compactado maior que o teto dela: quanto descompacta
PREVIA_DESCOMPACTADA_MAX = 64 * 1024 * 1024
# .xlsx: as folhas sao lidas em fluxo, mas o resto (tabela de textos, estilos)
# vai inteiro para a memoria — acima disto a planilha e recusada com o motivo
XLSX_FIXO_MAX = 256 * 1024 * 1024
_GRANDE = "o arquivo é grande demais para a pré-visualização — salve a fonte e use \"coletar agora\""
_SEPARADORES = (";", ",", "\t", "|")
_PAGINA = (b"<!doctype html", b"<html", b"<head", b"<body")


class ArquivoIlegivel(ValueError):
    """O arquivo nao e um CSV/planilha que este modo saiba ler. A mensagem vai
    para o painel."""


def normaliza(texto) -> str:
    """Sem acento, sem caixa e com um espaco so: 'IFDM  Saúde ' == 'ifdm saude'."""
    t = unicodedata.normalize("NFKD", str(texto)).encode("ascii", "ignore").decode()
    return " ".join(t.casefold().split())


def _casa(padrao: str, nome: str) -> bool:
    alvo = normaliza(nome)
    return any(fnmatch.fnmatchcase(alvo, normaliza(p)) for p in padrao.split("|") if p.strip())


def _varios(padrao: str) -> bool:
    """O padrao pode escolher mais de um item (curinga ou lista)?"""
    return any(c in padrao for c in "*?|[")


def _nomes(celulas: list) -> list[str]:
    """Nomes de coluna unicos; celula vazia vira coluna_N."""
    vistos: dict[str, int] = {}
    out = []
    for i, c in enumerate(celulas, 1):
        n = " ".join(str(c).split()) or f"coluna_{i}"
        vistos[n] = vistos.get(n, 0) + 1
        out.append(n if vistos[n] == 1 else f"{n}_{vistos[n]}")
    return out


def _celula(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, bool):
        return v
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return ""
        # o Excel guarda todo numero como decimal: 1501402.0 e o codigo 1501402
        return int(v) if v.is_integer() and abs(v) < 1e15 else v
    if isinstance(v, datetime):
        return v.date().isoformat() if v.time() == time(0) else v.isoformat(sep=" ")
    if isinstance(v, (date, time)):
        return v.isoformat()
    return v


def _registros(linhas: Iterable, extra: dict | None = None) -> Iterator[dict]:
    """Listas de celulas -> dicts. A primeira linha nao vazia da os nomes das
    colunas; linhas vazias ficam de fora; toda linha sai com todas as colunas
    do cabecalho; celula alem dele so entra se tiver conteudo (coluna_N)."""
    cab = None
    for linha in linhas:
        cels = [_celula(v) for v in linha]
        if not any(c != "" for c in cels):
            continue
        if cab is None:
            while cels and cels[-1] == "":
                cels.pop()
            cab = _nomes(cels)
            continue
        reg = dict(extra) if extra else {}
        for i, v in enumerate(cels):
            if i < len(cab):
                reg[cab[i]] = v
            elif v != "":
                reg[f"coluna_{i + 1}"] = v
        for nome in cab[len(cels):]:
            reg[nome] = ""  # linha mais curta que o cabecalho: as colunas existem, vazias
        yield reg


# ---------- texto (CSV) ----------


def _recusa_pagina(inicio: bytes) -> None:
    cabeca = inicio.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if cabeca.startswith(_PAGINA) or b"<html" in cabeca[:1024]:
        raise ArquivoIlegivel("o endereço devolveu uma página (HTML), não um arquivo de dados — "
                              "confira se o link é o do arquivo, e não o da página que o lista")
    if cabeca.startswith(b"<?xml") or cabeca.startswith(b"<"):
        raise ArquivoIlegivel("o endereço devolveu XML, que este modo não lê")
    if cabeca.startswith((b"{", b"[")):
        raise ArquivoIlegivel("o endereço devolveu JSON — use o modo \"API em JSON\"")


def _parece_binario(inicio: bytes) -> bool:
    if not inicio or inicio[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return False
    estranhos = sum(1 for b in inicio if b < 9 or 13 < b < 32)
    return estranhos > len(inicio) * 0.05


def _linhas_de_texto(bruto: IO[bytes], incompleto: bool = False) -> Iterator[str]:
    """Linhas de texto de um fluxo binario posicionavel. Cada linha que nao e
    UTF-8 valido e lida como Windows-1252: serve para arquivo todo em Latin-1
    e para os que misturam as duas coisas. `incompleto`: o arquivo foi cortado
    (previa de arquivo grande) — a ultima linha, que pode estar pela metade,
    fica de fora."""
    inicio = bruto.read(4)
    bruto.seek(0)
    if inicio[:2] in (b"\xff\xfe", b"\xfe\xff"):
        linhas: Iterator[str] = iter(io.TextIOWrapper(bruto, encoding="utf-16", errors="replace", newline=""))
    else:
        linhas = _linhas_8bits(bruto)
    if not incompleto:
        yield from linhas
        return
    anterior = None
    for linha in linhas:
        if anterior is not None:
            yield anterior
        anterior = linha


_QUEBRA = re.compile(rb"\r\n|\n|\r")


def _decodifica(linha: bytes) -> str:
    try:
        return linha.decode("utf-8")
    except UnicodeDecodeError:
        return linha.decode("cp1252", errors="replace")


def _linhas_8bits(bruto: IO[bytes]) -> Iterator[str]:
    """Linhas com qualquer quebra (CR LF, LF, CR sozinho — ha arquivos oficiais
    que misturam as tres), devolvidas com "\n" no fim."""
    resto = b""
    primeira = True
    while True:
        bloco = bruto.read(256 * 1024)
        if not bloco:
            break
        dados = resto + bloco.replace(b"\x00", b"")
        # um CR no fim do bloco pode ser a metade de um CR LF: espera o proximo
        segura = dados.endswith(b"\r")
        partes = _QUEBRA.split(dados[:-1] if segura else dados)
        resto = partes.pop() + (b"\r" if segura else b"")
        if len(resto) > CELULA_MAX:
            raise ArquivoIlegivel("o arquivo tem uma linha com mais de 32 MB — não parece texto")
        for parte in partes:
            texto = _decodifica(parte)
            if primeira:
                primeira = False
                texto = texto.removeprefix("\ufeff")
            yield texto + "\n"
    if resto:
        partes = _QUEBRA.split(resto)
        if partes[-1] == b"":
            partes.pop()
        for parte in partes:
            texto = _decodifica(parte)
            if primeira:
                primeira = False
                texto = texto.removeprefix("\ufeff")
            yield texto + "\n"


def _separador(amostra: list[str]) -> str:
    """O separador que divide as linhas da amostra em mais colunas, do jeito
    mais regular."""
    linhas = [ln for ln in amostra if ln.strip()][:30]
    melhor, nota = ";", 0.0
    for sep in _SEPARADORES:
        try:
            contagens = [len(r) for r in csv.reader(linhas, delimiter=sep) if r]
        except csv.Error:
            continue
        if not contagens:
            continue
        moda = max(set(contagens), key=contagens.count)
        if moda < 2:
            continue
        valor = moda * contagens.count(moda) / len(contagens)
        if valor > nota:
            melhor, nota = sep, valor
    return melhor


def _linhas_texto(bruto: IO[bytes], linha_cabecalho: int, incompleto: bool = False,
                  extra: dict | None = None) -> Iterator[dict]:
    inicio = bruto.read(2048)
    bruto.seek(0)
    _recusa_pagina(inicio)
    if _parece_binario(inicio):
        raise ArquivoIlegivel("o arquivo não é texto nem planilha .xlsx (formato não reconhecido) — "
                              "use o modo \"arquivo\" para guardá-lo como está")
    texto = _linhas_de_texto(bruto, incompleto)
    for _ in range(linha_cabecalho - 1):
        if next(texto, None) is None:
            return
    amostra = list(itertools.islice(texto, 50))
    leitor = csv.reader(itertools.chain(amostra, texto), delimiter=_separador(amostra))
    try:
        yield from _registros(leitor, extra)
    except csv.Error as exc:
        raise ArquivoIlegivel(f"não consegui ler o arquivo como CSV: {exc}") from exc


# ---------- planilha .xlsx ----------


def _confere_xlsx(arq: IO[bytes]) -> None:
    try:
        with zipfile.ZipFile(arq) as z:
            fixo = sum(m.file_size for m in z.infolist()
                       if m.filename.lower().endswith((".xml", ".rels"))
                       and not m.filename.lower().startswith("xl/worksheets/"))
    except (zipfile.BadZipFile, OSError, ValueError):
        return  # quem abre a planilha da o erro, com o motivo
    finally:
        arq.seek(0)
    if fixo > XLSX_FIXO_MAX:
        raise ArquivoIlegivel(f"a planilha tem {fixo // 2**20} MB de textos e estilos, que teriam de ir inteiros "
                              "para a memória — use o modo \"arquivo\" para guardá-la como está, ou peça os "
                              "dados em CSV")


def _linhas_xlsx(arq: IO[bytes], padrao_aba: str, linha_cabecalho: int,
                 extra: dict | None = None) -> Iterator[dict]:
    import openpyxl

    _confere_xlsx(arq)
    try:
        wb = openpyxl.load_workbook(arq, read_only=True, data_only=True)
    except Exception as exc:  # zip quebrado, xml invalido, senha...
        raise ArquivoIlegivel(f"não consegui abrir a planilha .xlsx: {exc}") from exc
    try:
        abas = list(wb.worksheets)
        if padrao_aba:
            escolhidas = [ws for ws in abas if _casa(padrao_aba, ws.title)]
            if not escolhidas:
                nomes = ", ".join(repr(ws.title) for ws in abas[:20])
                raise ArquivoIlegivel(f"a planilha não tem a aba {padrao_aba!r} — abas: {nomes}")
        else:
            escolhidas = abas[:1]
        marcar = len(escolhidas) > 1 or _varios(padrao_aba)
        for ws in escolhidas:
            # ha planilhas com a area declarada errada (ex.: "A1"): sem isto o
            # leitor para na area declarada e devolve uma celula so
            ws.reset_dimensions()
            base = dict(extra) if extra else {}
            if marcar:
                base["aba"] = ws.title.strip()
            valores = itertools.islice(ws.iter_rows(values_only=True), linha_cabecalho - 1, None)
            try:
                yield from _registros(valores, base or None)
            except ArquivoIlegivel:
                raise
            except Exception as exc:  # xml quebrado no meio da aba
                raise ArquivoIlegivel(f"a planilha .xlsx está corrompida (aba {ws.title!r}): {exc}") from exc
    finally:
        wb.close()


# ---------- .zip e .gz ----------


def _oculto(nome: str) -> bool:
    partes = nome.replace("\\", "/").split("/")
    return "__MACOSX" in partes or partes[-1].startswith(".")


def _linhas_zip(arq: IO[bytes], padrao: str, padrao_aba: str, linha_cabecalho: int) -> Iterator[dict]:
    with zipfile.ZipFile(arq) as z:
        membros = [m for m in z.infolist() if not m.is_dir() and not _oculto(m.filename)]
        dentro = ", ".join(m.filename for m in membros[:15]) + ("…" if len(membros) > 15 else "")
        if padrao:
            escolhidos = [m for m in membros
                          if _casa(padrao, m.filename) or _casa(padrao, m.filename.replace("\\", "/").rsplit("/", 1)[-1])]
            if not escolhidos:
                raise ArquivoIlegivel(f"o .zip não tem o arquivo {padrao!r} — dentro dele: {dentro or 'nada'}")
        else:
            dados = [m for m in membros if m.filename.lower().endswith(_EXT_DADOS)]
            if not dados:
                raise ArquivoIlegivel(f"o .zip não tem .csv nem .xlsx (dentro dele: {dentro or 'nada'}) — "
                                      "use o modo \"arquivo\" para guardá-lo inteiro")
            escolhidos = [max(dados, key=lambda m: m.file_size)]
        marcar = len(escolhidos) > 1 or _varios(padrao)
        limite = config.DESCOMPACTADO_MAX_BYTES
        for m in escolhidos:
            if m.flag_bits & 0x1:
                raise ArquivoIlegivel(f"o arquivo {m.filename!r} dentro do .zip tem senha")
            if m.file_size > limite:
                raise ArquivoIlegivel(f"o arquivo {m.filename!r} dentro do .zip tem {m.file_size // 2**20} MB "
                                      f"descompactado, acima do limite de {limite // 2**20} MB "
                                      "(DESCOMPACTADO_MAX_BYTES)")
            planilha = m.filename.lower().endswith(_EXT_PLANILHA)
            if planilha and m.file_size > config.ARQUIVO_MAX_BYTES:
                # um CSV e lido direto do .zip; a planilha tem de ser copiada para o disco
                raise ArquivoIlegivel(f"a planilha {m.filename!r} dentro do .zip tem {m.file_size // 2**20} MB, "
                                      f"acima do limite de {config.ARQUIVO_MAX_BYTES // 2**20} MB "
                                      "(ARQUIVO_MAX_BYTES)")
            extra = {"arquivo": m.filename.replace("\\", "/").rsplit("/", 1)[-1]} if marcar else None
            try:
                with z.open(m) as f:
                    if planilha:
                        # a planilha precisa de arquivo posicionavel: copia para o disco
                        with tempfile.TemporaryFile() as tmp:
                            shutil.copyfileobj(f, tmp, 1024 * 1024)
                            yield from _linhas_xlsx(tmp, padrao_aba, linha_cabecalho, extra)
                    else:
                        yield from _linhas_texto(f, linha_cabecalho, extra=extra)
            except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as exc:
                raise ArquivoIlegivel(f"o arquivo {m.filename!r} dentro do .zip está corrompido "
                                      f"ou usa uma compactação que não leio ({exc})") from exc


# ---------- pre-visualizacao de arquivo maior que o teto dela ----------
# So o comeco do arquivo foi baixado. Num .zip o indice fica no fim e nao veio:
# os arquivos de dentro sao lidos em sequencia, pelos cabecalhos locais.

_CAB_LOCAL = struct.Struct("<4sHHHHHIIIHH")


def _descompacta(arq: IO[bytes], desc, entrada_max: int | None = None) -> tuple[IO[bytes], int]:
    """Descompacta de `arq` (da posicao atual) o que houver, ate
    PREVIA_DESCOMPACTADA_MAX, para um arquivo temporario. Devolve (arquivo no
    comeco, bytes de entrada que sobraram depois do fim do fluxo)."""
    tmp = tempfile.TemporaryFile()
    try:
        total, dados = 0, b""
        while total < PREVIA_DESCOMPACTADA_MAX and not desc.eof:
            if not dados:
                n = 64 * 1024 if entrada_max is None else min(64 * 1024, entrada_max)
                dados = arq.read(n) if n else b""
                if not dados:
                    break
                if entrada_max is not None:
                    entrada_max -= len(dados)
            # com teto por chamada: um trecho pequeno nao vira gigabytes na memoria
            saida = desc.decompress(dados, min(1024 * 1024, PREVIA_DESCOMPACTADA_MAX - total))
            dados = desc.unconsumed_tail
            tmp.write(saida)
            total += len(saida)
        tmp.seek(0)
        return tmp, len(desc.unused_data) + len(dados)
    except zlib.error as exc:
        tmp.close()
        raise ArquivoIlegivel(f"o arquivo compactado está corrompido ({exc})") from exc
    except BaseException:
        tmp.close()
        raise


def _comeco_do_zip(arq: IO[bytes], padrao: str, linha_cabecalho: int, notas: list | None) -> Iterator[dict]:
    """As linhas do 1o arquivo de texto de um .zip cortado (ou do que `padrao`
    escolhe), ate onde o download chegou."""
    arq.seek(0)
    for _ in range(2000):
        cab = arq.read(_CAB_LOCAL.size)
        if len(cab) < _CAB_LOCAL.size or not cab.startswith(b"PK\x03\x04"):
            break
        _, _, flags, metodo, _, _, _, csize, _, nlen, elen = _CAB_LOCAL.unpack(cab)
        nome = arq.read(nlen).decode("utf-8" if flags & 0x800 else "cp437", errors="replace")
        extra = arq.read(elen)
        if csize == 0xFFFFFFFF:  # zip64: o tamanho de verdade vai no campo extra
            csize, i = 0, 0
            while i + 4 <= len(extra):
                tag, tam = struct.unpack_from("<HH", extra, i)
                if tag == 1 and tam >= 16:
                    csize = struct.unpack_from("<Q", extra, i + 12)[0]
                    break
                i += 4 + tam
        sem_tamanho = bool(flags & 0x8) and not csize  # tamanho so depois dos dados
        curto = nome.replace("\\", "/").rsplit("/", 1)[-1]
        if padrao:
            serve = _casa(padrao, nome) or _casa(padrao, curto)
        else:
            serve = nome.lower().endswith(_EXT_DADOS) and not _oculto(nome)
        if serve and nome.lower().endswith(_EXT_PLANILHA):
            break  # uma planilha precisa do arquivo inteiro
        if serve and not nome.endswith("/"):
            if flags & 0x1:
                raise ArquivoIlegivel(f"o arquivo {nome!r} dentro do .zip tem senha")
            if metodo == 8:
                tmp, _ = _descompacta(arq, zlib.decompressobj(-15))
            elif metodo == 0 and not sem_tamanho:
                tmp = tempfile.TemporaryFile()
                tmp.write(arq.read(min(csize, PREVIA_DESCOMPACTADA_MAX)))
                tmp.seek(0)
            else:
                break
            with tmp:
                if notas is not None:
                    notas.append(f"arquivo grande: a pré-visualização leu só o começo de {curto!r}, o primeiro "
                                 "arquivo de dados do .zip" if not padrao else
                                 f"arquivo grande: a pré-visualização leu só o começo de {curto!r}")
                yield from _linhas_texto(tmp, linha_cabecalho, incompleto=True)
            return
        # nao e este: pula para o proximo cabecalho
        if not sem_tamanho:
            arq.seek(csize, 1)
        elif metodo == 8:
            tmp, sobra = _descompacta(arq, zlib.decompressobj(-15))
            tmp.close()
            arq.seek(-sobra, 1)
            depois = arq.read(24)  # o resumo que vem depois dos dados tem de 12 a 24 bytes
            pos = depois.find(b"PK\x03\x04")
            if pos < 0:
                break
            arq.seek(pos - len(depois), 1)
        else:
            break
    raise ArquivoIlegivel(_GRANDE)


def _linhas_do_comeco(arq: IO[bytes], padrao: str, linha_cabecalho: int, notas: list | None) -> Iterator[dict]:
    arq.seek(0)
    inicio = arq.read(4)
    arq.seek(0)
    if inicio.startswith(b"PK\x03\x04"):
        yield from _comeco_do_zip(arq, padrao, linha_cabecalho, notas)
    elif inicio.startswith(b"\x1f\x8b"):
        tmp, _ = _descompacta(arq, zlib.decompressobj(31))  # 31 = formato gzip
        with tmp:
            yield from _linhas_texto(tmp, linha_cabecalho, incompleto=True)
    elif _tipo(arq) != "texto":  # .xls, PDF...: sai daqui com a recusa de sempre
        raise ArquivoIlegivel(_GRANDE)
    else:
        yield from _linhas_texto(arq, linha_cabecalho, incompleto=True)


def _tipo(arq: IO[bytes]) -> str:
    arq.seek(0)
    inicio = arq.read(8)
    arq.seek(0)
    if inicio.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        try:
            with zipfile.ZipFile(arq) as z:
                nomes = set(z.namelist())
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise ArquivoIlegivel(f"o arquivo .zip/.xlsx está corrompido ou incompleto ({exc})") from exc
        finally:
            arq.seek(0)
        if "xl/workbook.xml" in nomes:
            return "xlsx"
        if "mimetype" in nomes and "content.xml" in nomes:
            raise ArquivoIlegivel("planilha .ods (LibreOffice): este modo lê .xlsx e .csv — "
                                  "use o modo \"arquivo\" para guardar o original")
        if "word/document.xml" in nomes or "ppt/presentation.xml" in nomes:
            raise ArquivoIlegivel("o arquivo é um documento do Office, não uma planilha — "
                                  "use o modo \"arquivo\" para guardá-lo")
        return "zip"
    if inicio.startswith(b"\x1f\x8b"):
        return "gz"
    if inicio.startswith(b"\xd0\xcf\x11\xe0"):
        raise ArquivoIlegivel("planilha .xls (formato antigo do Excel): este modo lê .xlsx e .csv — "
                              "use o modo \"arquivo\" para guardar o original")
    if inicio.startswith(b"%PDF-"):
        raise ArquivoIlegivel("o endereço devolveu um PDF, não uma planilha — "
                              "use o modo \"arquivo\" para guardá-lo")
    return "texto"


def linhas(arq: IO[bytes], caminho: str = "", linha_cabecalho: int = 1,
           incompleto: bool = False, notas: list | None = None) -> Iterator[dict]:
    """As linhas de `arq` (arquivo binario posicionavel) como dicts.
    `incompleto`: o download parou no limite da pre-visualizacao — le o comeco
    de um CSV, solto ou compactado (.zip/.gz), sem a ultima linha; uma planilha
    .xlsx precisa do arquivo inteiro. `notas` recebe o que foi lido nesse caso."""
    caminho = (caminho or "").strip()
    membro, tem_aba, aba = caminho.partition("!")
    if incompleto:
        yield from _linhas_do_comeco(arq, membro.strip(), linha_cabecalho, notas)
        return
    tipo = _tipo(arq)
    if tipo == "xlsx":
        yield from _linhas_xlsx(arq, (aba if tem_aba else caminho).strip(), linha_cabecalho)
    elif tipo == "zip":
        yield from _linhas_zip(arq, membro.strip(), aba.strip(), linha_cabecalho)
    elif tipo == "gz":
        with gzip.GzipFile(fileobj=arq) as f:
            try:
                yield from _linhas_texto(f, linha_cabecalho)
            except (OSError, EOFError) as exc:
                raise ArquivoIlegivel(f"o arquivo .gz está corrompido ou incompleto ({exc})") from exc
    else:
        yield from _linhas_texto(arq, linha_cabecalho)
