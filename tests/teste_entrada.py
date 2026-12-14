"""Entrada dos conteineres (app/entrada.py): root por padrao; com APP_UID,
ajusta o dono das pastas gravaveis e larga o root antes de rodar o comando.
E os avisos de senha padrao / Flower sem senha na subida da API."""
import os
import pathlib
import tempfile

from app import entrada
from app.main import avisos_de_credenciais

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


def erro_de(fn):
    try:
        fn()
    except BaseException as e:  # noqa: BLE001 - SystemExit tambem
        return e
    return None


# ---------- APP_UID / APP_GID ----------
check(entrada._ids({}) is None and entrada._ids({"APP_UID": "  "}) is None, "sem APP_UID: root (padrao)")
check(entrada._ids({"APP_UID": "1000"}) == (1000, 1000), "so APP_UID: grupo com o mesmo numero")
check(entrada._ids({"APP_UID": "1000", "APP_GID": "2000"}) == (1000, 2000), "APP_UID e APP_GID")
check(entrada._ids({"APP_UID": "0"}) is None, "APP_UID=0 e root")
e = erro_de(lambda: entrada._ids({"APP_UID": "coletor"}))
check(isinstance(e, SystemExit) and "APP_UID" in str(e), f"nome em vez de numero: erro claro ({e})")

# ---------- ajusta_dono ----------
base = pathlib.Path(tempfile.mkdtemp())
(base / "sec" / "2024").mkdir(parents=True)
(base / "sec" / "2024" / "a.pdf").write_bytes(b"x")
(base / "sec" / "b.csv").write_bytes(b"y")
(base / ".drive").mkdir()
st = os.lstat(base)
trocados, avisos = [], []
n = entrada.ajusta_dono(str(base), st.st_uid + 1000, st.st_gid + 1000,
                        chown=lambda p, u, g: trocados.append(p), avisa=avisos.append)
check(n == 6 and len(trocados) == 6 and str(base) in trocados,
      f"pasta e tudo dentro (inclusive ocultos) passam para o usuario: {n}")
trocados.clear()
check(entrada.ajusta_dono(str(base), st.st_uid, st.st_gid, chown=lambda p, u, g: trocados.append(p),
                          avisa=avisos.append) == 0 and not trocados,
      "ja e do usuario: nada muda (subidas seguintes so conferem)")


def chown_recusa(p, u, g):
    if p.endswith("a.pdf"):
        raise PermissionError(1, "operacao nao permitida")


avisos.clear()
n = entrada.ajusta_dono(str(base), st.st_uid + 1000, st.st_gid + 1000, chown=chown_recusa, avisa=avisos.append)
check(n == 5 and any("AVISO" in a and "1 item" in a for a in avisos), f"item que nao muda vira aviso, nao erro: {avisos}")
check(entrada.ajusta_dono(str(base / "nao-existe"), 1, 1, chown=chown_recusa) == 0, "pasta inexistente: nada a fazer")
u2, g2 = st.st_uid + 1000, st.st_gid + 1000
check(not list(base.glob(".dono-*")), "passada com erro: sem marcador (a proxima confere tudo de novo)")

# marcador: depois de uma passada inteira sem erro, so a pasta e o primeiro nivel
trocados.clear()
entrada.ajusta_dono(str(base), u2, g2, chown=lambda p, u, g: trocados.append(p), avisa=avisos.append)
check((base / f".dono-{u2}-{g2}").exists() and len(trocados) == 6, "passada inteira sem erro grava o marcador")
trocados.clear()
n = entrada.ajusta_dono(str(base), u2, g2, chown=lambda p, u, g: trocados.append(p), avisa=avisos.append)
check(n == 3 and sorted(trocados) == sorted([str(base), str(base / "sec"), str(base / ".drive")]),
      f"com o marcador: so a pasta e o primeiro nivel (nao percorre os arquivos): {n}")
trocados.clear()
entrada.ajusta_dono(str(base), st.st_uid, st.st_gid, chown=lambda p, u, g: trocados.append(p), avisa=avisos.append)
check(not (base / f".dono-{u2}-{g2}").exists() and (base / f".dono-{st.st_uid}-{st.st_gid}").exists(),
      "outro APP_UID: apaga o marcador antigo e percorre tudo")

# ---------- main ----------
chamadas = []


def roda(env, euid=0, argv=("celery", "-A", "app.celery_app", "beat")):
    chamadas.clear()
    entrada.main(list(argv), env=env, euid=lambda: euid, chown=lambda *a: None,
                 executa=lambda prog, args: chamadas.append(("exec", prog, list(args))),
                 troca_usuario=lambda u, g: chamadas.append(("usuario", u, g)))
    return list(chamadas)


entrada.PASTAS_GRAVAVEIS = (str(base),)
env = {}
check(roda(env) == [("exec", "celery", ["celery", "-A", "app.celery_app", "beat"])],
      "sem APP_UID: so executa o comando (como root, igual antes)")
env = {"APP_UID": "1000", "APP_GID": "1001", "HOME": "/root"}
c = roda(env)
check(c == [("usuario", 1000, 1001), ("exec", "celery", ["celery", "-A", "app.celery_app", "beat"])]
      and env["HOME"] == "/tmp", f"com APP_UID: larga o root ANTES de executar, HOME gravavel ({c})")
check(roda({"APP_UID": "1000"}, euid=1000) == [("exec", "celery", ["celery", "-A", "app.celery_app", "beat"])],
      "ja sem root (ex.: docker run --user): so executa")
check((base / ".dono-1000-1001").exists(), "com APP_UID: marcador da passada inteira")
roda({})
check(not list(base.glob(".dono-*")), "subida como root (sem APP_UID): apaga o marcador (o root vai gravar arquivos)")
e = erro_de(lambda: entrada.main([], env={}))
check(isinstance(e, SystemExit), "sem comando: erro de uso")

# ---------- imagem e Beat ----------
raiz = pathlib.Path(__file__).resolve().parent.parent
dockerfile = (raiz / "Dockerfile").read_text(encoding="utf-8")
check('ENTRYPOINT ["python", "-m", "app.entrada"]' in dockerfile, "Dockerfile usa a entrada")
from app.celery_app import celery  # noqa: E402

check(celery.conf.beat_schedule_filename.startswith(tempfile.gettempdir()),
      f"agenda do Beat num lugar gravavel sem root: {celery.conf.beat_schedule_filename}")

# ---------- avisos de credenciais ----------
a = avisos_de_credenciais({})
check(len(a) == 4 and any("RABBITMQ_PASS" in x for x in a) and any("Flower" in x for x in a),
      f"tudo padrao: 4 avisos ({len(a)})")
a = avisos_de_credenciais({"RABBITMQ_PASS": "x1", "POSTGRES_PASSWORD": "x2", "BROWSERLESS_TOKEN": "x3",
                           "FLOWER_BASIC_AUTH": "admin:x4"})
check(a == [], f"senhas trocadas: nenhum aviso ({a})")
a = avisos_de_credenciais({"RABBITMQ_PASS": "x1", "POSTGRES_PASSWORD": "scraper", "BROWSERLESS_TOKEN": "x3",
                           "FLOWER_BASIC_AUTH": "  "})
check(len(a) == 2 and "POSTGRES_PASSWORD" in a[0] and "Flower" in a[1], f"so o que falta: {a}")

raise SystemExit(1 if falhas else 0)
