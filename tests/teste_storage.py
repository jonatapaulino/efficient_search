"""Armazenamento so na pasta (sem MinIO): gravar, ler, listar, mover, seguranca."""
import io

from app import storage

falhas = 0


def check(cond, msg):
    global falhas
    print(("OK   " if cond else "FALHA"), msg)
    falhas += 0 if cond else 1


check(storage.pronto(), f"pasta pronta: {storage.raiz()}")
storage.salvar(io.BytesIO(b"%PDF-1 abc"), "SESPA/folha/2025-01/a.csv")
check(storage.tamanho("SESPA/folha/2025-01/a.csv") == 10, "salvar + tamanho")
import os
import stat
if os.name == "posix":  # permissoes 644/600 so existem assim em POSIX (o servidor)
    modo = stat.S_IMODE(os.stat(storage.caminho("SESPA/folha/2025-01/a.csv")).st_mode)
    check(modo == 0o644, f"arquivo gravado legivel por todos (644): {oct(modo)}")
    antigo = storage.caminho("SESPA/antigo.csv"); antigo.write_bytes(b"x"); os.chmod(antigo, 0o600)
    oculto = storage.caminho(".drive/rclone.conf"); oculto.parent.mkdir(exist_ok=True); oculto.write_text("t")
    os.chmod(oculto, 0o600)
    storage.corrige_permissoes()
    check(stat.S_IMODE(os.stat(antigo).st_mode) == 0o644, "arquivo antigo (600) corrigido para 644")
    check(stat.S_IMODE(os.stat(oculto).st_mode) == 0o600, "pasta oculta (.drive) continua restrita")
    os.remove(antigo)

# ---- subpasta escolhida pelo usuario (envio ao Drive): nunca pasta oculta/de sistema ----
check(storage.subpasta_visivel(" /SESPA//folha/ ") == "SESPA/folha", "subpasta normalizada")
check(storage.subpasta_visivel("") == "" and storage.subpasta_visivel(None) == "", "vazio = a pasta inteira")
check(storage.subpasta_visivel("SEPLAD/pncp/documentos/_avulso") == "SEPLAD/pncp/documentos/_avulso",
      "pasta '_avulso' (de dados, em nivel interno) e aceita")
for ruim in (".drive", "./.drive", "SESPA/../.drive", "..", "../fora", "SESPA/.oculta", "_manutencao",
             "\\.drive", ".notificacoes/x"):
    try:
        storage.subpasta_visivel(ruim); ok = False
    except ValueError:
        ok = True
    check(ok, f"subpasta recusada: {ruim!r}")
check(storage.chave("raw-docs/SESPA/x.pdf") == "SESPA/x.pdf", "chave() tira o prefixo do banco")
storage.mover("SESPA/folha/2025-01/a.csv", "SESPA/folha/2025-01/b.csv")
check(not storage.existe("SESPA/folha/2025-01/a.csv") and storage.existe("SESPA/folha/2025-01/b.csv"), "mover")
with storage.abrir("SESPA/folha/2025-01/b.csv") as f:
    check(f.read() == b"%PDF-1 abc", "abrir le o conteudo")
check(list(storage.listar("SESPA")) == ["SESPA/folha/2025-01/b.csv"], "listar (sem temporarios)")
try:
    storage.caminho("../../etc/passwd"); ok = False
except ValueError:
    ok = True
check(ok, "recusa caminho fora da pasta (../)")
storage.remover("SESPA/folha/2025-01/b.csv")
check(not storage.existe("SESPA/folha/2025-01/b.csv"), "remover")


class _Quebra(io.BytesIO):
    def read(self, *a):
        raise OSError("disco cheio (simulado)")


try:
    storage.salvar(_Quebra(b"x"), "SESPA/parcial.pdf")
except OSError:
    pass
check(not storage.existe("SESPA/parcial.pdf") and not any("parcial" in k for k in storage.listar()),
      "falha no meio da gravacao nao deixa arquivo pela metade")

# o conteudo vai para o disco ANTES do rename (queda de energia nao deixa o nome final vazio)
ordem = []
fsync_real, replace_real = storage.os.fsync, storage.os.replace
storage.os.fsync = lambda fd: ordem.append("fsync") or fsync_real(fd)
storage.os.replace = lambda a, b: ordem.append("rename") or replace_real(a, b)
try:
    storage.salvar(io.BytesIO(b"%PDF-1 duravel"), "SESPA/duravel.pdf")
finally:
    storage.os.fsync, storage.os.replace = fsync_real, replace_real
check(ordem[:2] == ["fsync", "rename"] and storage.tamanho("SESPA/duravel.pdf") == 14,
      f"fsync do conteudo antes do rename ({ordem})")

print("\nRESULTADO:", "tudo OK" if falhas == 0 else f"{falhas} falha(s)")
raise SystemExit(1 if falhas else 0)
