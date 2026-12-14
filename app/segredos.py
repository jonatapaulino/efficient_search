"""Segredos do sistema: autorizacao do Google Drive e senha do e-mail de aviso.

Ficam numa pasta PROPRIA (config.SEGREDOS_DIR), fora da pasta de arquivos. Tudo
o que lista, compacta, envia ao Drive ou mostra os arquivos baixados trabalha
naquela pasta, e um segredo guardado dentro dela podia sair junto. As versoes
anteriores gravavam em <arquivos>/.drive e <arquivos>/.notificacoes: migra()
traz o arquivo para ca na primeira leitura e apaga o antigo — so se a pasta
nova for um volume (ver _persistente).
"""
import logging
import os
import tempfile

log = logging.getLogger(__name__)
_avisou_sem_volume = False


def _apaga(caminho: str) -> None:
    try:
        os.remove(caminho)
    except FileNotFoundError:
        pass


def grava(caminho: str, conteudo: str) -> None:
    """Grava `conteudo` so para o dono (0600), de forma atomica: temporario ao
    lado + rename (uma queda no meio nunca deixa o segredo pela metade)."""
    pasta = os.path.dirname(os.path.abspath(caminho))
    os.makedirs(pasta, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=pasta, prefix=".gravando-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(conteudo)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, caminho)
    except BaseException:
        _apaga(tmp)
        raise


def _cria_se_nao_existe(caminho: str, conteudo: str) -> None:
    """Como grava(), mas nunca sobrescreve: se outro processo (api e workers
    migram ao mesmo tempo) ou o usuario ja gravou o novo, o dele vale."""
    pasta = os.path.dirname(os.path.abspath(caminho))
    os.makedirs(pasta, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=pasta, prefix=".migrando-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(conteudo)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        try:
            os.link(tmp, caminho)  # atomico e falha se o destino ja existe
        except FileExistsError:
            pass
        except OSError:  # sistema de arquivos sem hard link
            if not os.path.exists(caminho):
                os.replace(tmp, caminho)
    finally:
        _apaga(tmp)


def _persistente(caminho: str) -> bool:
    """A pasta do segredo esta num volume (montagem propria, a pasta ou uma
    acima dela, fora a raiz)? Sem volume — imagem nova com um docker-compose.yml
    antigo — cada conteiner teria a sua copia na camada efemera: apagar o
    original perderia o segredo na recriacao, e os outros conteineres (api,
    workers) nao o achariam mais."""
    p = os.path.dirname(os.path.abspath(caminho))
    while os.path.dirname(p) != p:  # a raiz do sistema e sempre montagem: nao conta
        try:
            if os.path.ismount(p):
                return True
        except OSError:
            return False
        p = os.path.dirname(p)
    return False


def migra(antigo: str, novo: str) -> None:
    """Copia o segredo do local antigo para o novo (se o novo nao existe; senao
    vale o novo) e apaga o antigo se o novo estiver num volume. Sem volume o
    antigo fica (escondido, fora do que e listado/compactado/enviado). Falhas so
    vao para o log: o pior caso e o painel pedir para conectar a conta (ou
    digitar a senha) de novo."""
    global _avisou_sem_volume
    if not antigo or os.path.abspath(antigo) == os.path.abspath(novo):
        return
    try:
        if not os.path.exists(antigo):
            return
        if not os.path.exists(novo):
            with open(antigo, encoding="utf-8", newline="") as f:
                conteudo = f.read()
            _cria_se_nao_existe(novo, conteudo)
        if not _persistente(novo):
            if not _avisou_sem_volume:
                _avisou_sem_volume = True
                log.warning("A pasta de segredos (%s) nao e um volume: o segredo foi copiado, mas o original "
                            "em %s fica (use o docker-compose.yml desta versao, volume segredos-data)",
                            os.path.dirname(os.path.abspath(novo)), antigo)
            return
        _apaga(antigo)
        try:
            os.rmdir(os.path.dirname(antigo))  # a pasta oculta antiga, se ficou vazia
        except OSError:
            pass
        log.info("Segredo movido para fora da pasta de arquivos: %s", novo)
    except FileNotFoundError:
        pass  # outro processo migrou no mesmo instante
    except OSError:
        log.exception("Nao consegui mover o segredo de %s para %s", antigo, novo)


def apaga(*caminhos: str) -> None:
    """Apaga o segredo em todos os locais (o atual e o antigo)."""
    for c in caminhos:
        if c:
            _apaga(c)
