#!/usr/bin/env python3
"""Gera app/static/mapa-para.json: o mapa do Para em hexagonos, usado na abertura do painel.

Cada hexagono pertence ao municipio que ocupa a maior parte dele, e todos os 144 municipios
ficam com pelo menos um (os muito pequenos recebem o hexagono vizinho mais proximo). Junto vao
os nomes, os codigos do IBGE e o contorno do estado repetido em volta do mapa (os "aneis").

Fonte da malha: IBGE, API de malhas geograficas v3 (dado publico, uso livre com citacao da fonte).

Uso (so precisa rodar de novo se a malha municipal mudar):
    python ferramentas/gerar_mapa_para.py                  # baixa a malha do IBGE
    python ferramentas/gerar_mapa_para.py malha.geojson    # usa um arquivo ja baixado
So a biblioteca padrao do Python, nada para instalar.
"""
import gzip
import json
import math
import sys
import urllib.request
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
SAIDA = RAIZ / "app" / "static" / "mapa-para.json"
MALHA = ("https://servicodados.ibge.gov.br/api/v3/malhas/estados/15"
         "?formato=application/vnd.geo%2Bjson&qualidade=minima&intrarregiao=municipio")
ALTURA = 1000  # altura do mapa nas unidades do arquivo
HEXAGONOS = 640  # quantidade desejada (aproximada)
ANEIS = (30, 68, 116, 176, 250, 340, 446)  # distancia de cada anel ate o estado, nas mesmas unidades

sys.path.insert(0, str(RAIZ))
from app.municipios_pa import MUNICIPIOS_PA  # noqa: E402


def le_malha(caminho: str | None) -> dict:
    if caminho:
        return json.loads(Path(caminho).read_text(encoding="utf-8"))
    pedido = urllib.request.Request(MALHA, headers={"Accept-Encoding": "gzip"})
    with urllib.request.urlopen(pedido, timeout=120) as resposta:
        corpo = resposta.read()
    return json.loads(gzip.decompress(corpo) if corpo[:2] == b"\x1f\x8b" else corpo)


def dentro(anel: list, x: float, y: float) -> bool:
    achou = False
    j = len(anel) - 1
    for i in range(len(anel)):
        xi, yi = anel[i]
        xj, yj = anel[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            achou = not achou
        j = i
    return achou


class Municipio:
    def __init__(self, codigo: int, poligonos: list):
        self.codigo = codigo
        self.poligonos = poligonos  # [[anel externo, buracos...], ...] ja projetados
        pontos = [p for pol in poligonos for p in pol[0]]
        self.caixa = (min(p[0] for p in pontos), min(p[1] for p in pontos),
                      max(p[0] for p in pontos), max(p[1] for p in pontos))
        self.centro = ((self.caixa[0] + self.caixa[2]) / 2, (self.caixa[1] + self.caixa[3]) / 2)

    def contem(self, x: float, y: float) -> bool:
        x0, y0, x1, y1 = self.caixa
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            return False
        return any(dentro(pol[0], x, y) and not any(dentro(b, x, y) for b in pol[1:]) for pol in self.poligonos)


def projeta(malha: dict) -> tuple[list[Municipio], float, float]:
    """Graus para unidades do arquivo: centro em (0, 0), y para baixo, altura = ALTURA."""
    cosseno = math.cos(math.radians(4))  # latitude media do estado
    brutos = {}
    for f in malha["features"]:
        g = f["geometry"]
        grupos = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        brutos[int(f["properties"]["codarea"])] = [[[(lon * cosseno, -lat) for lon, lat in a] for a in pol] for pol in grupos]
    pontos = [p for pols in brutos.values() for pol in pols for p in pol[0]]
    x0, x1 = min(p[0] for p in pontos), max(p[0] for p in pontos)
    y0, y1 = min(p[1] for p in pontos), max(p[1] for p in pontos)
    escala = ALTURA / (y1 - y0)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    municipios = [
        Municipio(c, [[[((x - cx) * escala, (y - cy) * escala) for x, y in a] for a in pol] for pol in pols])
        for c, pols in sorted(brutos.items())
    ]
    return municipios, (x1 - x0) * escala, ALTURA


def amostras(raio: float) -> list[tuple[float, float]]:
    """37 pontos espalhados pelo hexagono, para achar o dono da maior parte dele."""
    passo = raio * math.sqrt(3) / 7
    pontos = []
    for q in range(-3, 4):
        for r in range(max(-3, -q - 3), min(3, -q + 3) + 1):
            pontos.append((passo * (q + r / 2) * 1.0, passo * r * math.sqrt(3) / 2))
    return pontos


def tessela(municipios: list[Municipio], largura: float, altura: float, raio: float) -> list[dict]:
    dx, dy = raio * math.sqrt(3), raio * 1.5
    colunas, linhas = int(largura / dx) + 2, int(altura / dy) + 2
    x0, y0 = -largura / 2 - dx / 4, -altura / 2
    pontos = amostras(raio)
    celulas = []
    for lin in range(linhas):
        for col in range(colunas):
            x, y = x0 + dx * (col + 0.5 * (lin & 1)), y0 + dy * lin
            votos: dict[int, int] = {}
            perto = [i for i, m in enumerate(municipios)
                     if m.caixa[0] - raio <= x <= m.caixa[2] + raio and m.caixa[1] - raio <= y <= m.caixa[3] + raio]
            for px, py in pontos:
                for i in perto:
                    if municipios[i].contem(x + px, y + py):
                        votos[i] = votos.get(i, 0) + 1
                        break
            if sum(votos.values()) >= len(pontos) * 0.46:
                celulas.append({"x": x, "y": y, "col": col, "lin": lin, "votos": votos, "dono": max(votos, key=votos.get)})
    return celulas


def garante_todos(celulas: list[dict], municipios: list[Municipio]) -> int:
    """Municipio pequeno que nao ganhou nenhum hexagono recebe um do vizinho que tem de sobra."""
    trocados = 0
    for i, m in enumerate(municipios):
        if any(c["dono"] == i for c in celulas):
            continue
        quantos: dict[int, int] = {}
        for c in celulas:
            quantos[c["dono"]] = quantos.get(c["dono"], 0) + 1
        livres = [c for c in celulas if quantos[c["dono"]] > 1]
        livres.sort(key=lambda c: (-c["votos"].get(i, 0), math.dist((c["x"], c["y"]), m.centro)))
        escolhido = min(livres[:400], key=lambda c: math.dist((c["x"], c["y"]), m.centro) - 2 * c["votos"].get(i, 0))
        escolhido["dono"] = i
        trocados += 1
    return trocados


def pinta(celulas: list[dict]) -> list[int]:
    """Um de cinco tons por municipio, sem repetir entre vizinhos (como num mapa politico)."""
    por_lugar = {(c["col"], c["lin"]): c["dono"] for c in celulas}
    vizinhos: dict[int, set[int]] = {i: set() for i in range(144)}
    for (col, lin), dono in por_lugar.items():
        desvio = lin & 1
        for dc, dl in ((1, 0), (desvio, 1), (desvio - 1, 1)):
            outro = por_lugar.get((col + dc, lin + dl))
            if outro is not None and outro != dono:
                vizinhos[dono].add(outro)
                vizinhos[outro].add(dono)
    tom = [-1] * 144
    usados = [0] * 5
    for i in sorted(range(144), key=lambda k: -len(vizinhos[k])):
        livres = [t for t in range(5) if all(tom[v] != t for v in vizinhos[i])] or list(range(5))
        tom[i] = min(livres, key=lambda t: usados[t])  # equilibra a quantidade de cada tom
        usados[tom[i]] += 1
    return tom


# ---------- aneis: o contorno do estado repetido cada vez mais longe ----------

def distancia_1d(f: list[float]) -> list[float]:
    n = len(f)
    v, z, d = [0] * n, [0.0] * (n + 1), [0.0] * n
    k = 0
    z[0], z[1] = -math.inf, math.inf
    for q in range(1, n):
        while True:
            s = ((f[q] + q * q) - (f[v[k]] + v[k] * v[k])) / (2 * q - 2 * v[k])
            if s > z[k]:
                break
            k -= 1
        k += 1
        v[k] = q
        z[k], z[k + 1] = s, math.inf
    k = 0
    for q in range(n):
        while z[k + 1] < q:
            k += 1
        d[q] = (q - v[k]) ** 2 + f[v[k]]
    return d


def campo_de_distancia(celulas: list[dict], raio: float, lado: int, passo: float) -> list[list[float]]:
    meio = lado / 2
    grade = [[1e9] * lado for _ in range(lado)]
    alcance = int(raio / passo) + 1
    for c in celulas:
        gx, gy = c["x"] / passo + meio, c["y"] / passo + meio
        for iy in range(max(0, int(gy) - alcance), min(lado, int(gy) + alcance + 2)):
            for ix in range(max(0, int(gx) - alcance), min(lado, int(gx) + alcance + 2)):
                if math.hypot(ix - gx, iy - gy) * passo <= raio * 1.02:
                    grade[iy][ix] = 0.0
    grade = [distancia_1d(lin) for lin in grade]
    grade = [list(c) for c in zip(*[distancia_1d(list(col)) for col in zip(*grade)])]
    grade = [[math.sqrt(v) * passo for v in lin] for lin in grade]
    for _ in range(3):  # alisa as quinas dos hexagonos
        for _eixo in range(2):
            grade = [[(lin[max(0, i - 2)] + lin[max(0, i - 1)] + lin[i] + lin[min(lado - 1, i + 1)] + lin[min(lado - 1, i + 2)]) / 5
                      for i in range(lado)] for lin in grade]
            grade = [list(c) for c in zip(*grade)]
    return grade


def contorno(grade: list[list[float]], nivel: float, passo: float) -> list[tuple[float, float]]:
    """Marching squares: devolve a maior linha fechada em que o campo vale `nivel`."""
    lado = len(grade)
    meio = lado / 2
    segmentos: dict[tuple, list[tuple]] = {}

    def cruza(a, b):
        va, vb = grade[a[1]][a[0]], grade[b[1]][b[0]]
        t = (nivel - va) / (vb - va)
        return (round(a[0] + (b[0] - a[0]) * t, 4), round(a[1] + (b[1] - a[1]) * t, 4))

    for y in range(lado - 1):
        for x in range(lado - 1):
            quinas = [(x, y), (x + 1, y), (x + 1, y + 1), (x, y + 1)]
            cima = [grade[q[1]][q[0]] > nivel for q in quinas]
            cortes = [cruza(quinas[i], quinas[(i + 1) % 4]) for i in range(4) if cima[i] != cima[(i + 1) % 4]]
            for i in range(0, len(cortes) - 1, 2):
                segmentos.setdefault(cortes[i], []).append(cortes[i + 1])
                segmentos.setdefault(cortes[i + 1], []).append(cortes[i])
    melhor: list = []
    visitados = set()
    for inicio in segmentos:
        if inicio in visitados:
            continue
        linha, atual = [], inicio
        while atual is not None and atual not in visitados:
            visitados.add(atual)
            linha.append(atual)
            atual = next((p for p in segmentos[atual] if p not in visitados), None)
        if len(linha) > len(melhor):
            melhor = linha
    return [((x - meio) * passo, (y - meio) * passo) for x, y in melhor]


def reamostra(linha: list[tuple[float, float]], quantos: int) -> list[int]:
    """Mesma quantidade de pontos em todos os aneis, com o mesmo espaco entre eles."""
    fechada = linha + [linha[0]]
    acumulado = [0.0]
    for a, b in zip(fechada, fechada[1:]):
        acumulado.append(acumulado[-1] + math.dist(a, b))
    saida, j = [], 0
    for i in range(quantos):
        alvo = acumulado[-1] * i / quantos
        while acumulado[j + 1] < alvo:
            j += 1
        trecho = acumulado[j + 1] - acumulado[j] or 1
        t = (alvo - acumulado[j]) / trecho
        a, b = fechada[j], fechada[j + 1]
        saida += [round(a[0] + (b[0] - a[0]) * t), round(a[1] + (b[1] - a[1]) * t)]
    return saida


def main() -> None:
    malha = le_malha(sys.argv[1] if len(sys.argv) > 1 else None)
    municipios, largura, altura = projeta(malha)
    nomes = dict(MUNICIPIOS_PA)
    assert len(municipios) == len(nomes) == 144, "a malha nao tem os 144 municipios"

    # raio que da a quantidade desejada: procura por tentativa
    raio = 25.0
    for _ in range(6):
        celulas = tessela(municipios, largura, altura, raio)
        if abs(len(celulas) - HEXAGONOS) <= 6:
            break
        raio *= math.sqrt(len(celulas) / HEXAGONOS)
    trocados = garante_todos(celulas, municipios)
    donos = {c["dono"] for c in celulas}
    assert len(donos) == 144, f"{144 - len(donos)} municipio(s) sem hexagono"

    passo = 8.0
    lado = int((ALTURA + 2 * ANEIS[-1] + 160) / passo)
    campo = campo_de_distancia(celulas, raio, lado, passo)
    aneis = [reamostra(contorno(campo, d, passo), 96) for d in ANEIS]

    ordem = sorted(range(144), key=lambda i: municipios[i].codigo)
    tons = pinta(celulas)
    posicao = {i: n for n, i in enumerate(ordem)}
    x0 = min(c["x"] - raio * math.sqrt(3) * (c["col"] + 0.5 * (c["lin"] & 1)) for c in celulas)
    dados = {
        "fonte": "IBGE, malha municipal (API de malhas geograficas v3)",
        "raio": round(raio, 2),
        "x0": round(x0, 2),
        "y0": round(-altura / 2, 2),
        "codigos": [municipios[i].codigo for i in ordem],
        "nomes": [nomes[municipios[i].codigo] for i in ordem],
        "tons": [tons[i] for i in ordem],  # 0 a 4; vizinhos nunca repetem
        # tres numeros por hexagono: coluna, linha e posicao do municipio em "nomes"
        "hex": [n for c in sorted(celulas, key=lambda c: (c["lin"], c["col"])) for n in (c["col"], c["lin"], posicao[c["dono"]])],
        "aneis": aneis,
    }
    SAIDA.write_text(json.dumps(dados, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
    print(f"{SAIDA.name}: {len(celulas)} hexagonos, {len(donos)} municipios ({trocados} pequenos acomodados), "
          f"{len(aneis)} aneis, {SAIDA.stat().st_size} bytes")


if __name__ == "__main__":
    main()
