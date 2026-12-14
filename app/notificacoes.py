"""Aviso por e-mail quando o servidor recebe arquivos novos.

A configuracao (destinatarios, servidor de e-mail, senha) fica num arquivo
protegido (0600) na pasta de segredos, igual a conta do Drive: nada de .env nem
de codigo. O envio e UM e-mail por coleta, com a lista dos arquivos novos e um
link para baixar cada um (nao anexa arquivo: e-mail nao aguenta o tamanho).
"""
import json
import logging
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from html import escape

from app import config, segredos

log = logging.getLogger(__name__)

CAMINHO = os.getenv("NOTIFICACOES_CONFIG") or os.path.join(config.SEGREDOS_DIR, "notificacoes.json")
# local das versoes anteriores (dentro da pasta de arquivos): migrado na 1a leitura
CAMINHO_ANTIGO = os.path.join(config.ARQUIVOS_DIR, ".notificacoes", "config.json")
MAX_LISTA = 60  # arquivos listados por e-mail; o resto vira "e mais N"
_EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")

PADRAO = {
    "ativa": False,
    "destinatarios": [],
    "smtp_host": "",
    "smtp_porta": 587,
    "smtp_usuario": "",
    "smtp_senha": "",
    "remetente": "",
    "url_painel": "",
}


def lista_de_emails(texto) -> list[str]:
    """'a@x.com, b@y.com; c@z.com' (ou lista) -> enderecos validos, sem repetir."""
    if isinstance(texto, str):
        texto = re.split(r"[,;\s]+", texto)
    vistos: list[str] = []
    for e in texto or []:
        e = str(e).strip().lower()
        if not e:
            continue
        if not _EMAIL.match(e):
            raise ValueError(f"E-mail inválido: {e}")
        if e not in vistos:
            vistos.append(e)
    return vistos


def carregar() -> dict:
    segredos.migra(CAMINHO_ANTIGO, CAMINHO)
    try:
        with open(CAMINHO, encoding="utf-8") as f:
            dados = json.load(f)
    except (OSError, ValueError):
        dados = {}
    if not isinstance(dados, dict):
        dados = {}
    return {**PADRAO, **{k: v for k, v in dados.items() if k in PADRAO}}


def salvar(dados: dict) -> dict:
    """Valida e grava. Senha vazia mantem a ja gravada (o painel nunca a mostra),
    MAS so para o mesmo servidor: trocar o servidor de e-mail exige digitar a
    senha de novo — senao a senha guardada seria entregue ao servidor novo."""
    atual = carregar()
    novo = {**atual}
    if "destinatarios" in dados:
        novo["destinatarios"] = lista_de_emails(dados["destinatarios"])
    for k in ("smtp_host", "smtp_usuario", "remetente", "url_painel"):
        if k in dados and dados[k] is not None:
            novo[k] = str(dados[k]).strip()
    if dados.get("smtp_porta"):
        porta = int(dados["smtp_porta"])
        if not 1 <= porta <= 65535:
            raise ValueError("Porta inválida")
        novo["smtp_porta"] = porta
    if dados.get("smtp_senha"):
        novo["smtp_senha"] = str(dados["smtp_senha"])
    elif str(novo["smtp_host"] or "").lower() != str(atual["smtp_host"] or "").lower() and atual["smtp_senha"]:
        if novo["smtp_usuario"]:
            raise ValueError("Ao trocar o servidor de e-mail, digite a senha de novo "
                             "(por segurança, a senha guardada não é enviada a outro servidor)")
        novo["smtp_senha"] = ""  # servidor novo sem login: a senha antiga nao serve mais
    if novo["url_painel"] and not re.match(r"^https?://", novo["url_painel"]):
        raise ValueError("O endereço do painel deve começar com http:// ou https://")
    novo["url_painel"] = novo["url_painel"].rstrip("/")
    if "ativa" in dados:
        novo["ativa"] = bool(dados["ativa"])
    if novo["ativa"]:
        faltam = [n for n, v in (("destinatários", novo["destinatarios"]), ("servidor de e-mail", novo["smtp_host"]),
                                 ("endereço do painel", novo["url_painel"])) if not v]
        if faltam:
            raise ValueError("Para ativar, preencha: " + ", ".join(faltam))
    segredos.grava(CAMINHO, json.dumps(novo, ensure_ascii=False))
    return novo


def publico(cfg: dict) -> dict:
    """Configuracao para o painel: sem a senha."""
    return {**{k: v for k, v in cfg.items() if k != "smtp_senha"}, "tem_senha": bool(cfg.get("smtp_senha"))}


def _tamanho(n) -> str:
    if not n:
        return "—"
    for unidade in ("B", "KB", "MB", "GB"):
        if n < 1024 or unidade == "GB":
            return f"{n:.0f} {unidade}" if unidade == "B" else f"{n:.1f} {unidade}".replace(".", ",")
        n /= 1024


def montar(grupos: list[dict], url_painel: str) -> tuple[str, str, str]:
    """grupos: [{'fonte': 'SEPLAD', 'itens': [{'id','nome','bytes'}...], 'total': N}]
    -> (assunto, texto, html)."""
    total = sum(g["total"] for g in grupos)
    fontes = ", ".join(g["fonte"] for g in grupos)
    assunto = f"{total} arquivo{'s' if total != 1 else ''} novo{'s' if total != 1 else ''} coletado{'s' if total != 1 else ''} — {fontes}"
    if len(assunto) > 150:
        assunto = assunto[:147] + "..."
    txt, htm = [f"O servidor recebeu {total} arquivo(s) novo(s).\n"], [f"<p>O servidor recebeu <b>{total}</b> arquivo(s) novo(s).</p>"]
    for g in grupos:
        txt.append(f"\n{g['fonte']} — {g['total']} arquivo(s)")
        htm.append(f"<h3 style='margin-bottom:4px'>{escape(g['fonte'])} — {g['total']} arquivo(s)</h3><ul>")
        for i in g["itens"]:
            link = f"{url_painel}/api/v1/documents/{i['id']}/file?download=true"
            txt.append(f"  - {i['nome']} ({_tamanho(i['bytes'])})\n    {link}")
            htm.append(f"<li><a href='{escape(link)}'>{escape(i['nome'])}</a> ({_tamanho(i['bytes'])})</li>")
        resto = g["total"] - len(g["itens"])
        if resto > 0:
            txt.append(f"  ... e mais {resto}. Veja todos no painel: {url_painel}/ui")
            htm.append(f"<li>… e mais {resto}. <a href='{escape(url_painel)}/ui'>Ver todos no painel</a></li>")
        htm.append("</ul>")
    rodape = "Os links abrem no painel do servidor (precisa estar com o acesso ao painel aberto)."
    txt.append("\n" + rodape)
    htm.append(f"<p style='color:#666;font-size:12px'>{escape(rodape)}</p>")
    return assunto, "\n".join(txt), "".join(htm)


def enviar(cfg: dict, assunto: str, texto: str, html: str | None = None) -> None:
    msg = EmailMessage()
    msg["Subject"] = assunto
    msg["From"] = cfg["remetente"] or cfg["smtp_usuario"] or "coletor@localhost"
    msg["To"] = ", ".join(cfg["destinatarios"])
    msg.set_content(texto)
    if html:
        msg.add_alternative(html, subtype="html")
    porta = int(cfg["smtp_porta"])
    if porta == 465:
        smtp = smtplib.SMTP_SSL(cfg["smtp_host"], porta, timeout=30, context=ssl.create_default_context())
    else:
        smtp = smtplib.SMTP(cfg["smtp_host"], porta, timeout=30)
    with smtp:
        if porta != 465:
            smtp.starttls(context=ssl.create_default_context())
        if cfg["smtp_usuario"]:
            smtp.login(cfg["smtp_usuario"], cfg["smtp_senha"])
        smtp.send_message(msg)
