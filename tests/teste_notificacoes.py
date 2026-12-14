"""Aviso por e-mail de arquivos novos: configuracao, texto e quem entra no aviso."""
import os
import stat

from app import notificacoes, segredos, tasks
from app.database import SessionLocal, init_db
from app.models import Documento, DownloadStatus, JobStatus, ScrapingJob, Secretaria

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


# --- lista de e-mails ---
check(notificacoes.lista_de_emails("A@x.com, b@y.com; a@x.com\n c@z.com") == ["a@x.com", "b@y.com", "c@z.com"],
      "separa por virgula/ponto e virgula, tira repetidos e poe em minusculas")
try:
    notificacoes.lista_de_emails("ok@x.com, sem-arroba")
    check(False, "e-mail invalido deveria dar erro")
except ValueError:
    check(True, "e-mail invalido e recusado")

# --- configuracao: grava protegida, nao mostra a senha, exige o minimo para ativar ---
from pathlib import Path  # noqa: E402

raiz = Path(os.environ["ARQUIVOS_DIR"]).resolve()
cam = Path(notificacoes.CAMINHO).resolve()
check(raiz not in cam.parents, f"config do e-mail (com a senha) fica fora da pasta de arquivos ({cam})")
# versao antiga gravava em <arquivos>/.notificacoes/config.json: migra na primeira leitura
antigo = Path(notificacoes.CAMINHO_ANTIGO)
antigo.parent.mkdir(parents=True, exist_ok=True)
antigo.write_text('{"smtp_host": "smtp.velho.com", "smtp_senha": "s1"}', encoding="utf-8")
segredos._persistente = lambda caminho: False  # sem o volume segredos-data: o original fica
c0 = notificacoes.carregar()
check(c0["smtp_host"] == "smtp.velho.com" and antigo.exists() and cam.exists(),
      "segredos sem volume: config copiada e o original mantido")
segredos._persistente = lambda caminho: True
c0 = notificacoes.carregar()
check(c0["smtp_host"] == "smtp.velho.com" and not antigo.exists() and cam.exists(),
      "config antiga migrada para a pasta de segredos (e apagada da pasta de arquivos)")
os.remove(cam)
try:
    notificacoes.salvar({"ativa": True, "destinatarios": "a@x.com"})
    check(False, "ativar sem servidor/painel deveria dar erro")
except ValueError as exc:
    check("servidor de e-mail" in str(exc) and "endereço do painel" in str(exc), f"ativar sem o minimo e recusado: {exc}")
cfg = notificacoes.salvar({
    "ativa": True, "destinatarios": "a@x.com, b@y.com, c@z.com", "smtp_host": "smtp.x.com", "smtp_porta": 587,
    "smtp_usuario": "u@x.com", "smtp_senha": "segredo", "url_painel": "http://srv:8000/",
})
check(cfg["url_painel"] == "http://srv:8000" and len(cfg["destinatarios"]) == 3, "grava os 3 destinatarios e limpa a barra final")
check("smtp_senha" not in notificacoes.publico(cfg) and notificacoes.publico(cfg)["tem_senha"], "o painel nunca recebe a senha")
if os.name == "posix":
    check(stat.S_IMODE(os.stat(notificacoes.CAMINHO).st_mode) == 0o600, "arquivo com a senha so o dono le (0600)")
cfg2 = notificacoes.salvar({"smtp_senha": "", "ativa": False})
check(cfg2["smtp_senha"] == "segredo" and not cfg2["ativa"], "senha vazia mantem a que ja existia")
cfg2 = notificacoes.salvar({"smtp_host": "SMTP.X.COM", "smtp_porta": 465, "smtp_senha": ""})
check(cfg2["smtp_senha"] == "segredo", "mesmo servidor (so mudou a porta/maiusculas): mantem a senha")
try:
    notificacoes.salvar({"smtp_host": "smtp.outro-servidor.com", "smtp_senha": ""})
    ok = False
except ValueError as exc:
    ok = "digite a senha de novo" in str(exc)
check(ok and notificacoes.carregar()["smtp_host"].lower() == "smtp.x.com",
      "trocar o servidor sem digitar a senha e recusado (a senha nao vai para outro servidor)")
cfg2 = notificacoes.salvar({"smtp_host": "smtp.outro-servidor.com", "smtp_senha": "nova"})
check(cfg2["smtp_senha"] == "nova", "trocar o servidor com a senha nova funciona")
cfg2 = notificacoes.salvar({"smtp_host": "smtp.x.com", "smtp_porta": 587, "smtp_senha": "segredo"})
check(cfg2["smtp_host"] == "smtp.x.com" and cfg2["smtp_senha"] == "segredo", "volta ao servidor original")

# --- texto do e-mail ---
grupos = [{"fonte": "SEPLAD", "total": 3, "itens": [{"id": "abc", "nome": "a.pdf", "bytes": 2048},
                                                    {"id": "def", "nome": "b.xlsx", "bytes": 5 * 1024 * 1024}]}]
assunto, texto, html = notificacoes.montar(grupos, "http://srv:8000")
check("3 arquivos novos coletados" in assunto and "SEPLAD" in assunto, f"assunto: {assunto}")
check("http://srv:8000/api/v1/documents/abc/file?download=true" in texto and "e mais 1" in texto, "link de cada arquivo e o 'e mais N'")
check("<a href='http://srv:8000/api/v1/documents/def/file?download=true'>b.xlsx</a>" in html and "5,0 MB" in html, "html com link e tamanho")

# --- quem entra no aviso (banco) ---
init_db()
with SessionLocal() as s:
    sec = Secretaria(sigla="AVISO_T", url_base="https://x.pa.gov.br")
    s.add(sec)
    s.flush()
    fim = ScrapingJob(secretaria_id=sec.id, status=JobStatus.COMPLETED)
    rodando = ScrapingJob(secretaria_id=sec.id, status=JobStatus.RUNNING)
    s.add_all([fim, rodando])
    s.flush()

    def doc(n, job, st):
        return Documento(secretaria_id=sec.id, job_id=job.id, url_origem=f"https://x.pa.gov.br/{n}.pdf",
                         minio_path=f"AVISO_T/{n}.pdf", tamanho_bytes=100, status_download=st)

    s.add_all([doc(1, fim, DownloadStatus.SUCCESS), doc(2, fim, DownloadStatus.SUCCESS),
               doc(3, fim, DownloadStatus.FAILED), doc(4, rodando, DownloadStatus.SUCCESS)])
    s.commit()

    grupos, ids = tasks.novos_para_avisar(s)
    check(len(ids) == 2 and grupos[0]["total"] == 2, f"so baixados de coleta encerrada ({len(ids)}): falha e coleta rodando ficam de fora")
    check([i["nome"] for i in grupos[0]["itens"]] == ["1.pdf", "2.pdf"], "nome do arquivo vem do caminho guardado")

    grupos, ids = tasks.novos_para_avisar(s, limite_lista=1)
    check(len(grupos[0]["itens"]) == 1 and grupos[0]["total"] == 2 and len(ids) == 2, "lista corta no limite, mas o total e os ids sao completos")

    n = tasks.marcar_como_avisados(s)
    check(n == 3, f"ao ativar, o que ja existia (3 baixados) e marcado como avisado ({n})")
    check(tasks.novos_para_avisar(s)[1] == [], "depois de marcar, nada e avisado de novo")

# --- a task: so age se ativada; envia 1 vez e marca ---
enviados = []
notificacoes.enviar = lambda cfg, assunto, texto, html=None: enviados.append(assunto)
with SessionLocal() as s:
    sec = s.query(Secretaria).filter_by(sigla="AVISO_T").one()
    fim = s.query(ScrapingJob).filter_by(status=JobStatus.COMPLETED).first()
    s.add(Documento(secretaria_id=sec.id, job_id=fim.id, url_origem="https://x.pa.gov.br/novo.pdf",
                    minio_path="AVISO_T/novo.pdf", tamanho_bytes=10, status_download=DownloadStatus.SUCCESS))
    s.commit()

notificacoes.salvar({"ativa": False})
check(tasks.avisar_novos() == "desativado" and not enviados, "desativado: nao manda nada")
notificacoes.salvar({"ativa": True})
check(tasks.avisar_novos() == "avisou 1" and len(enviados) == 1, f"ativado: 1 e-mail para o 1 arquivo novo ({enviados})")
check(tasks.avisar_novos() == "nada novo" and len(enviados) == 1, "segunda rodada nao repete o aviso")


def quebra(*a, **k):
    raise OSError("sem rede")


with SessionLocal() as s:
    fim = s.query(ScrapingJob).filter_by(status=JobStatus.COMPLETED).first()
    s.add(Documento(secretaria_id=fim.secretaria_id, job_id=fim.id, url_origem="https://x.pa.gov.br/outro.pdf",
                    minio_path="AVISO_T/outro.pdf", tamanho_bytes=10, status_download=DownloadStatus.SUCCESS))
    s.commit()
notificacoes.enviar = quebra
check(tasks.avisar_novos() == "falhou", "e-mail que nao sai nao derruba a task")
notificacoes.enviar = lambda cfg, assunto, texto, html=None: enviados.append(assunto)
check(tasks.avisar_novos() == "avisou 1", "e depois que a rede volta, o aviso sai (nada foi perdido)")

raise SystemExit(1 if falhas else 0)
