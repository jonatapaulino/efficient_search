"""Painel sem login: pedidos forjados por OUTROS sites (CSRF / DNS rebinding) sao
recusados, e segredos (cabecalhos das fontes) nao saem na API."""
import asyncio
import json

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import coleta, config, seguranca
from app.database import SessionLocal, init_db
from app.main import app
from app.models import ScrapingJob, Secretaria

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


def recusa(metodo, **cab):
    return seguranca.motivo_recusa(metodo, {k.replace("_", "-"): v for k, v in cab.items()})


# ---------- regras (sem HTTP) ----------
for host in ("localhost:8000", "127.0.0.1:8000", "[::1]:8000", "192.168.0.10:8000", "localhost", "app.localhost:8000"):
    check(recusa("GET", host=host) is None, f"Host aceito: {host}")
for host in ("evil.example:8000", "attacker.com", "localhost:abc", "localhost.evil.com:8000"):
    m = recusa("GET", host=host)
    check(m is not None and "PAINEL_HOSTS" in m, f"Host desconhecido recusado (DNS rebinding): {host}")
check(recusa("GET") is None, "sem Host (cliente HTTP/1.0): passa")

L = "localhost:8000"
check(recusa("POST", host=L, origin="http://localhost:8000") is None, "POST do proprio painel: passa")
check(recusa("POST", host=L) is None, "POST sem Origin nem Sec-Fetch-Site (curl/script): passa")
check(recusa("POST", host=L, sec_fetch_site="same-origin") is None, "Sec-Fetch-Site same-origin: passa")
check(recusa("POST", host=L, sec_fetch_site="none") is None, "Sec-Fetch-Site none (digitado pelo usuario): passa")
for origin in ("http://evil.example", "http://localhost:8001", "http://127.0.0.1:8000", "null",
               "https://localhost:8000.evil.example", "file://", "http://localhost"):
    check(recusa("POST", host=L, origin=origin) is not None, f"POST com Origin de outro site recusado: {origin}")
for metodo in ("PUT", "PATCH", "DELETE"):
    check(recusa(metodo, host=L, origin="http://evil.example") is not None, f"{metodo} de outro site recusado")
check(recusa("POST", host=L, sec_fetch_site="cross-site") is not None, "Sec-Fetch-Site cross-site recusado")
check(recusa("POST", host=L, sec_fetch_site="same-site") is not None,
      "Sec-Fetch-Site same-site recusado (outra porta do mesmo computador, ex.: :8001)")
check(recusa("GET", host=L, origin="http://evil.example") is None, "GET nao muda nada: Origin nao importa")

# nome publicado (tunel/proxy) so com PAINEL_HOSTS
P = "painel.exemplo.gov.br"
check(recusa("GET", host=P) is not None, "nome publicado sem PAINEL_HOSTS: recusado (com instrucao)")
config.PAINEL_HOSTS[:] = [P]
check(recusa("GET", host=P) is None, "nome em PAINEL_HOSTS: aceito")
check(recusa("POST", host=P, origin=f"https://{P}") is None, "proxy com TLS (Origin https, Host sem porta): passa")
check(recusa("POST", host="localhost:8000", origin=f"https://{P}") is None,
      "proxy que troca o Host: Origin de PAINEL_HOSTS passa")
check(recusa("POST", host=P, origin="https://evil.example") is not None, "com PAINEL_HOSTS, outro site continua recusado")
config.PAINEL_HOSTS[:] = ["*"]
check(recusa("GET", host="qualquer.nome") is None, "PAINEL_HOSTS=* desliga a checagem de Host")
check(recusa("POST", host="qualquer.nome", origin="http://evil.example") is not None,
      "... mas nao a de Origin")
config.PAINEL_HOSTS[:] = []

# ---------- pedidos vindos do conteiner do Chrome ----------
check(seguranca._ip_normal("::ffff:172.21.0.6") == "172.21.0.6", "IPv4 dentro de IPv6: mesmo endereco")
check(seguranca._ip_normal("testclient") is None and seguranca._ip_normal(None) is None,
      "cliente sem IP (teste, soquete local): ignorado")

CHROME, API_NA_REDE, PORTA_DO_DOCKER = "172.21.0.6", "172.21.0.5", "172.21.0.1"
consultas = []


def com_nomes(tabela):
    """Troca a consulta de nomes por uma tabela fixa (sem DNS de verdade)."""
    async def falso(nome):
        consultas.append(nome)
        if nome not in tabela:
            raise OSError("nome nao existe")
        return list(tabela[nome])
    seguranca._resolve = falso
    seguranca._navegador.update(ate=0.0, ips=frozenset())


def pedido(cliente, metodo="GET", origin=None):
    """Passa um pedido pelo middleware. Devolve (status, chegou_na_aplicacao)."""
    chegou, enviados = [], []

    async def aplicacao(scope, receive, send):
        chegou.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(mensagem):
        enviados.append(mensagem)

    cab = [(b"host", f"{API_NA_REDE}:8000".encode())]
    if origin:
        cab.append((b"origin", origin.encode()))
    scope = {"type": "http", "method": metodo, "path": "/api/v1/secretarias", "headers": cab,
             "client": (cliente, 40000) if cliente else None}
    asyncio.run(seguranca.ProtecaoDeOrigem(aplicacao)(scope, receive, send))
    return enviados[0]["status"], bool(chegou)


com_nomes({"browserless": [CHROME]})
check(pedido(PORTA_DO_DOCKER) == (200, True), "pedido de quem usa o painel (pela porta publicada): passa")
check(consultas == ["browserless"], f"o endereco do Chrome sai do BROWSERLESS_URL ({consultas})")
check(pedido(CHROME) == (403, False), "GET vindo do conteiner do Chrome: recusado, nem chega na aplicacao")
check(pedido(CHROME, "POST") == (403, False), "POST sem Origin vindo do Chrome (nao e pagina, e o processo): recusado")
check(pedido(f"::ffff:{CHROME}") == (403, False), "o mesmo endereco em IPv6: recusado")
check(pedido(None) == (200, True) and pedido("127.0.0.1") == (200, True),
      "sem endereco de cliente / o proprio conteiner (healthcheck): passa")
check(len(consultas) == 1, f"dentro do prazo nao consulta o nome de novo ({len(consultas)} consulta(s))")

# o Chrome foi recriado e ganhou outro IP: vale o novo, o antigo deixa de ser recusado
com_nomes({"browserless": ["172.21.0.9"]})
check(pedido("172.21.0.9") == (403, False) and pedido(CHROME) == (200, True),
      "conteiner recriado com outro IP: o novo e recusado, o antigo nao")

# Chrome fora do ar / instalacao sem Docker: nada e recusado e nada quebra
com_nomes({})
check(pedido(CHROME) == (200, True), "nome do Chrome nao resolve: ninguem e recusado")
com_nomes({"browserless": ["127.0.0.1", "::1"]})
check(pedido("192.168.0.20") == (200, True) and not seguranca._navegador["ips"],
      "Chrome na propria maquina (sem Docker): nao da para separar, nao recusa")
config_url = config.BROWSERLESS_URL
config.BROWSERLESS_URL = "http://chrome.interno:3000"
com_nomes({"chrome.interno": ["10.0.0.7"]})
check(pedido("10.0.0.7") == (403, False) and consultas[-1] == "chrome.interno",
      "BROWSERLESS_URL com outro nome: e esse o endereco recusado")
config.BROWSERLESS_URL = config_url
com_nomes({})

# ---------- app de verdade (middleware ligado) ----------
init_db()
cli = TestClient(app, base_url="http://localhost:8000")
corpo = json.dumps({"link": "1MfMx7GMbiHaSGlv6u-00kHcjGspAy22A", "subpasta": ".drive"})


def jobs_drive():
    with SessionLocal() as s:
        return s.execute(select(func.count(ScrapingJob.id)).where(ScrapingJob.tipo == "drive")).scalar_one()


antes = jobs_drive()
# o ataque comprovado: fetch no-cors de outro site, sem Content-Type (sem preflight)
r = cli.post("/api/v1/drive/enviar", content=corpo,
             headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"})
check(r.status_code == 403 and jobs_drive() == antes, f"POST forjado por outro site: 403, nada criado ({r.status_code})")
r = cli.post("/api/v1/drive/enviar", content=corpo, headers={"Content-Type": "application/json",
                                                              "Origin": "http://localhost:8000"})
check(r.status_code == 400, f"o painel continua funcionando (chega na rota: {r.status_code} {r.json()})")
r = cli.get("/api/v1/secretarias", headers={"Host": "evil.example:8000"})
check(r.status_code == 403, f"leitura via DNS rebinding (Host de outro site): {r.status_code}")
r = cli.get("/api/v1/secretarias", headers={"Host": "127.0.0.1:8000"})
check(r.status_code == 200, f"leitura pelo IP: {r.status_code}")
r = cli.get("/ui/", headers={"Host": "evil.example:8000"})
check(r.status_code == 403, "o proprio painel (HTML) tambem exige Host conhecido")

# ---------- cabecalhos das fontes (chaves de API) nao saem na API ----------
cab = "Authorization: Bearer segredo-123\nX-Api-Key: k-456\nAccept: application/json"
cfg = coleta.ColetaConfig(url="https://203.0.113.10/api?p={page}", cabecalhos=cab)
with SessionLocal() as s:
    sec = Secretaria(sigla="SEGTEST", url_base=cfg.url, tipo="coleta", coleta_json=cfg.model_dump_json())
    s.add(sec)
    s.commit()
    sec_id = sec.id
lista = cli.get("/api/v1/secretarias").json()
sc = next(x for x in lista if x["sigla"] == "SEGTEST")
texto = json.dumps(lista)
check("segredo-123" not in texto and "k-456" not in texto, "GET /secretarias nao devolve os valores")
check(sc["coleta"]["cabecalhos"].splitlines() == [f"Authorization: {coleta.MASCARA}", f"X-Api-Key: {coleta.MASCARA}",
                                                  f"Accept: {coleta.MASCARA}"],
      f"so os nomes, com mascara: {sc['coleta']['cabecalhos']!r}")

# salvar o formulario sem mexer: os valores guardados continuam
novo = {**sc["coleta"], "max_paginas": 3,
        "cabecalhos": sc["coleta"]["cabecalhos"] + "\nX-Novo: valor-novo\nX-Sem-Guardado: " + coleta.MASCARA}
r = cli.put(f"/api/v1/coletas/{sec_id}", json=novo, headers={"Origin": "http://localhost:8000"})
with SessionLocal() as s:
    guardado = s.get(Secretaria, sec_id).coleta
check(r.status_code == 200 and guardado["max_paginas"] == 3, f"PUT aceito ({r.status_code})")
check(guardado["cabecalhos"].splitlines() == ["Authorization: Bearer segredo-123", "X-Api-Key: k-456",
                                              "Accept: application/json", "X-Novo: valor-novo"],
      f"valores mascarados restaurados, novo gravado, mascara sem valor descartada: {guardado['cabecalhos']!r}")
check("segredo-123" not in r.text, "a resposta do PUT tambem vem mascarada")
# trocar um valor de verdade
novo["cabecalhos"] = f"Authorization: Bearer outro\nX-Api-Key: {coleta.MASCARA}"
cli.put(f"/api/v1/coletas/{sec_id}", json=novo, headers={"Origin": "http://localhost:8000"})
with SessionLocal() as s:
    guardado = s.get(Secretaria, sec_id).coleta
check(guardado["cabecalhos"] == "Authorization: Bearer outro\nX-Api-Key: k-456",
      f"valor editado substitui; linha removida some: {guardado['cabecalhos']!r}")

# "Testar" durante a edicao usa os valores guardados
usados = []
coleta.testar = lambda c: usados.append(c.cabecalhos) or {"total_na_pagina": 0, "colunas": [], "linhas": []}
cli.post(f"/api/v1/coletas/testar?fonte={sec_id}", json=novo, headers={"Origin": "http://localhost:8000"})
check(usados and usados[-1] == "Authorization: Bearer outro\nX-Api-Key: k-456",
      "testar a fonte em edicao manda os valores guardados (nao a mascara)")
cli.post("/api/v1/coletas/testar", json=novo, headers={"Origin": "http://localhost:8000"})
check(usados[-1] == "Authorization: Bearer outro", "testar sem fonte: a linha mascarada nao e enviada ao site")

# outro site + mascara: a chave guardada nao vai junto (nem no Testar, nem ao salvar)
n_usados = len(usados)
outro = {**novo, "url": "https://198.51.100.7/coleta?p={page}"}
r = cli.post(f"/api/v1/coletas/testar?fonte={sec_id}", json=outro, headers={"Origin": "http://localhost:8000"})
check(r.status_code == 400 and len(usados) == n_usados and "198.51.100.7" in r.json()["detail"],
      f"testar com outro site e a mascara: recusado sem ir ao site ({r.status_code})")
r = cli.put(f"/api/v1/coletas/{sec_id}", json=outro, headers={"Origin": "http://localhost:8000"})
with SessionLocal() as s:
    guardado = s.get(Secretaria, sec_id).coleta
check(r.status_code == 400 and guardado["url"].startswith("https://203.0.113.10/"),
      f"salvar com outro site e a mascara: recusado, a fonte fica como estava ({r.status_code})")
outro["cabecalhos"] = "Authorization: Bearer digitado-de-novo"
r = cli.put(f"/api/v1/coletas/{sec_id}", json=outro, headers={"Origin": "http://localhost:8000"})
with SessionLocal() as s:
    guardado = s.get(Secretaria, sec_id).coleta
check(r.status_code == 200 and guardado["cabecalhos"] == "Authorization: Bearer digitado-de-novo",
      f"outro site com os valores digitados de novo: aceito ({r.status_code})")
mesmo = {**outro, "cabecalhos": f"Authorization: {coleta.MASCARA}", "url": "https://198.51.100.7/outra?p={page}"}
r = cli.put(f"/api/v1/coletas/{sec_id}", json=mesmo, headers={"Origin": "http://localhost:8000"})
with SessionLocal() as s:
    guardado = s.get(Secretaria, sec_id).coleta
check(r.status_code == 200 and guardado["cabecalhos"] == "Authorization: Bearer digitado-de-novo",
      f"mesmo site, outro caminho: a mascara recebe o valor guardado ({r.status_code})")

print("\nRESULTADO:", "tudo OK" if falhas == 0 else f"{falhas} falha(s)")
raise SystemExit(1 if falhas else 0)
