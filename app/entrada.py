"""Entrada dos conteineres (ENTRYPOINT da imagem): roda o comando pedido.

Padrao: como root, igual sempre foi (instalacoes antigas continuam iguais).

Com APP_UID (e, opcional, APP_GID) no .env, roda SEM root, com esse usuario
numerico — ex.: APP_UID=1000 e APP_GID=1000, o dono da pasta de downloads no
servidor (veja `id -u` e `id -g`). Antes de largar o root, passa para esse
usuario o que ainda for de outro dono nas pastas que o sistema grava (arquivos
baixados e segredos): nas instalacoes antigas tudo foi gravado pelo root. Na
primeira subida isso percorre a pasta inteira (pode demorar com muitos
arquivos) e grava o marcador .dono-<uid>-<gid>; nas seguintes confere so a
pasta e o primeiro nivel. Rodar como root (sem APP_UID) ou com outro APP_UID
apaga o marcador. Para forcar a passada inteira: apague o arquivo
.dono-* da pasta e reinicie (ex.: depois de um 'docker compose exec' como root).

Sem root, um processo invadido (ex.: por uma pagina maliciosa aberta pela
coleta) nao tem privilegio de root dentro do conteiner.
"""
import os
import sys
from typing import Callable

PASTAS_GRAVAVEIS = ("/downloads", "/segredos")
_PREFIXO_MARCADOR = ".dono-"


def _ids(env) -> tuple[int, int] | None:
    """(uid, gid) pedidos em APP_UID/APP_GID; None = rodar como root (padrao)."""
    uid = (env.get("APP_UID") or "").strip()
    if not uid:
        return None
    gid = (env.get("APP_GID") or "").strip() or uid
    if not (uid.isdigit() and gid.isdigit()):
        raise SystemExit(f"APP_UID/APP_GID invalidos ({uid!r}/{gid!r}): use os numeros, ex.: APP_UID=1000")
    if int(uid) == 0:
        return None
    return int(uid), int(gid)


def esquece_marcadores(pasta: str, exceto: str | None = None) -> None:
    """Apaga os marcadores de passada completa da pasta (menos `exceto`): quem
    roda como root ou com outro APP_UID grava arquivos de outro dono, e a
    proxima subida com APP_UID tem de percorrer tudo de novo."""
    try:
        nomes = os.listdir(pasta)
    except OSError:
        return
    for nome in nomes:
        caminho = os.path.join(pasta, nome)
        if nome.startswith(_PREFIXO_MARCADOR) and caminho != exceto:
            try:
                os.remove(caminho)
            except OSError:
                pass


def ajusta_dono(pasta: str, uid: int, gid: int, chown: Callable | None = None,
                avisa: Callable[[str], None] | None = None) -> int:
    """Passa para uid:gid o que, dentro de `pasta` (ela inclusive), ainda e de
    outro dono. Nao segue links. Devolve quantos itens mudaram; os que nao deu
    para mudar (pasta montada de outro sistema, so leitura) so viram aviso.

    Depois de uma passada inteira sem erro grava o marcador; com ele, confere so
    a pasta e o primeiro nivel (o resto o proprio usuario gravou) — percorrer
    centenas de milhares de arquivos a cada subida, em cada conteiner, atrasava
    a subida (e o atualizar.sh desiste depois de 2 min)."""
    chown = chown or os.lchown
    avisa = avisa or (lambda m: print(m, file=sys.stderr, flush=True))
    if not os.path.isdir(pasta):
        return 0
    marcador = os.path.join(pasta, f"{_PREFIXO_MARCADOR}{uid}-{gid}")
    esquece_marcadores(pasta, exceto=marcador)
    completa = not os.path.exists(marcador)
    mudou = erros = 0

    def um(caminho: str) -> None:
        nonlocal mudou, erros
        try:
            st = os.lstat(caminho)
            if st.st_uid != uid or st.st_gid != gid:
                chown(caminho, uid, gid)
                mudou += 1
        except OSError:
            erros += 1

    um(pasta)
    if completa:
        for raiz, dirs, arqs in os.walk(pasta):
            for nome in dirs + arqs:
                if not (raiz == pasta and nome.startswith(_PREFIXO_MARCADOR)):
                    um(os.path.join(raiz, nome))
    else:
        try:
            nomes = os.listdir(pasta)
        except OSError:
            nomes, erros = [], erros + 1
        for nome in nomes:
            if not nome.startswith(_PREFIXO_MARCADOR):
                um(os.path.join(pasta, nome))
    if completa and not erros:
        try:
            with open(marcador, "w", encoding="ascii") as f:
                f.write("pasta inteira conferida; apague este arquivo para conferir de novo\n")
        except OSError:
            pass  # pasta so leitura: confere tudo de novo na proxima subida
    if mudou:
        avisa(f"entrada: {mudou} item(ns) de {pasta} passaram para {uid}:{gid}")
    if erros:
        avisa(f"entrada: AVISO — {erros} item(ns) de {pasta} continuam com outro dono "
              f"(o sistema pode nao conseguir grava-los como {uid}:{gid})")
    return mudou


def main(argv: list[str] | None = None, env=None, euid: Callable[[], int] | None = None,
         chown: Callable | None = None, executa: Callable | None = None,
         troca_usuario: Callable[[int, int], None] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if env is None else env
    if not argv:
        raise SystemExit("uso: python -m app.entrada <comando> [argumentos...]")
    euid = euid or getattr(os, "geteuid", lambda: -1)
    ids = _ids(env)
    if ids is None and euid() == 0:
        for pasta in PASTAS_GRAVAVEIS:  # como root: o que for gravado agora e do root
            esquece_marcadores(pasta)
    if ids and euid() == 0:
        uid, gid = ids
        for pasta in PASTAS_GRAVAVEIS:
            ajusta_dono(pasta, uid, gid, chown=chown)
        # sem entrada no /etc/passwd: o HOME do root nao e gravavel para o usuario
        env["HOME"] = "/tmp"
        (troca_usuario or _troca_usuario)(uid, gid)
    (executa or os.execvp)(argv[0], argv)


def _troca_usuario(uid: int, gid: int) -> None:
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


if __name__ == "__main__":
    main()
