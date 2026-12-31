#!/usr/bin/env python3
"""Importação de Reels públicos do Instagram usando yt-dlp.

O Instagram pode devolver uma resposta vazia para IPs de datacenter, mesmo
quando o Reels é público. Este módulo prioriza cookies armazenados em variável do Railway, quando presentes,
e tenta anonimamente apenas quando não existe sessão configurada.

Variáveis aceitas:
- INSTAGRAM_COOKIES_B64: conteúdo de cookies.txt codificado em Base64 (recomendado)
- INSTAGRAM_COOKIES: conteúdo bruto do cookies.txt no formato Netscape
- INSTAGRAM_FORCE_IPV4: "1" para forçar IPv4
"""

from __future__ import annotations

import base64
import math
import os
import re
import tempfile
import time
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPCookieProcessor, Request, build_opener
from pathlib import Path
from instagram_urls import InstagramURLInvalid, normalizar_url_instagram as _normalizar_url

import yt_dlp
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.networking.exceptions import HTTPError as YtdlpHTTPError

# curl-cffi permite ao yt-dlp imitar o TLS de um navegador real.
try:
    import curl_cffi  # noqa: F401
    from yt_dlp.networking.impersonate import ImpersonateTarget
    _TEM_IMPERSONATE = True
except Exception:
    ImpersonateTarget = None
    _TEM_IMPERSONATE = False


class InstagramImportError(RuntimeError):
    """Erro esperado e seguro para mostrar ao usuário."""


class InstagramSessionError(InstagramImportError):
    """A sessão configurada não pôde ser usada pelo importador."""


def _etapa_instagram(url):
    """Produz somente rótulos fixos. Não registrar URLs, parâmetros ou cookies."""
    partes = urlsplit(url or "")
    caminho = partes.path.lower()
    host = partes.hostname or ""
    if host.endswith((".cdninstagram.com", ".fbcdn.net")):
        return "arquivo_midia"
    if host != "instagram.com" and not host.endswith(".instagram.com"):
        return "outra"
    if caminho.startswith("/accounts/login"):
        return "login"
    if caminho.startswith("/api/v1/media/"):
        return "api_midia"
    if caminho.startswith("/api/"):
        return "api_consulta"
    if caminho in ("", "/"):
        return "pagina_inicial"
    return "pagina_publicacao"


def _segundos_de_espera(valor):
    """Retry-After pode ser uma duração em segundos ou uma data HTTP."""
    if valor:
        try:
            if valor.strip().isdigit():
                return max(1, int(valor))
            data = parsedate_to_datetime(valor)
            return max(1, math.ceil(data.timestamp() - time.time()))
        except (ValueError, TypeError, OSError, OverflowError):
            pass
    return 60  # Pausa local quando o Instagram não especifica um prazo.


class InstagramRateLimitError(InstagramImportError):
    def __init__(self, retry_after=None, etapa="indeterminada"):
        self.segundos = _segundos_de_espera(retry_after)
        self.etapa = etapa
        self.com_cabecalho = bool(retry_after)
        super().__init__(
            "O Instagram limitou as requisições (HTTP 429). "
            "Tente mais tarde ou envie o vídeo em MP4."
        )


class _InstagramDL(yt_dlp.YoutubeDL):
    def report_warning(self, message, only_once=False):
        # O extrator da versão fixada descarta a sessão depois deste aviso
        # e tenta de novo anonimamente. Preserve a causa da primeira falha.
        if (self.params.get("cookiefile") and
                "The provided Instagram account cookies are no longer valid" in message):
            raise InstagramSessionError(
                "O importador não conseguiu usar a sessão do Instagram. "
                "Confira o login no Instagram e atualize os cookies no Railway. "
                "A importação foi interrompida antes de tentar sem login."
            )
        return super().report_warning(message, only_once=only_once)

    def urlopen(self, req):
        # Interrompe inclusive consultas opcionais do extrator no primeiro 429.
        try:
            return super().urlopen(req)
        except YtdlpHTTPError as exc:
            if exc.status != 429:
                raise
            espera = exc.response.headers.get("Retry-After")
            etapa = _etapa_instagram(exc.response.url)
            exc.close()
            raise InstagramRateLimitError(espera, etapa) from exc


def normalizar_url_instagram(url: str) -> str:
    try:
        return _normalizar_url(url)
    except InstagramURLInvalid as exc:
        raise InstagramImportError(str(exc)) from exc


def _criar_arquivo_cookies_temporario() -> str | None:
    """Cria cookies.txt temporário a partir das variáveis do Railway."""
    conteudo: str | None = None

    cookies_b64 = os.environ.get("INSTAGRAM_COOKIES_B64", "").strip()
    cookies_raw = os.environ.get("INSTAGRAM_COOKIES", "").strip()

    if cookies_b64:
        try:
            conteudo = base64.b64decode(cookies_b64, validate=True).decode("utf-8")
        except Exception as exc:
            raise InstagramSessionError(
                "A variável INSTAGRAM_COOKIES_B64 está inválida. Gere novamente o Base64 do cookies.txt."
            ) from exc
    elif cookies_raw:
        # Railway pode salvar quebras de linha como os caracteres literais \n.
        conteudo = cookies_raw.replace("\\n", "\n")

    if not conteudo:
        return None

    if "# Netscape HTTP Cookie File" not in conteudo and "\t.instagram.com\t" not in conteudo:
        raise InstagramSessionError(
            "Os cookies do Instagram não parecem estar no formato Netscape cookies.txt."
        )

    arquivo = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix="_instagram_cookies.txt",
        delete=False,
    )
    try:
        arquivo.write(conteudo)
        if not conteudo.endswith("\n"):
            arquivo.write("\n")
        return arquivo.name
    finally:
        arquivo.close()


class _SemRedirecionamento(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _ler_sessao(cookiefile: str) -> YoutubeDLCookieJar:
    # Mesmas regras do extrator para #HttpOnly_, expiração zero e domínio.
    jar = YoutubeDLCookieJar(cookiefile)
    try:
        jar.load()
    except (OSError, ValueError) as exc:
        raise InstagramSessionError("Não foi possível ler o arquivo de cookies do Instagram.") from exc
    cookies = jar.get_cookies_for_url("https://www.instagram.com/")
    if not any(c.name == "sessionid" and c.value for c in cookies):
        raise InstagramSessionError(
            "O arquivo de cookies não tem um sessionid utilizável para www.instagram.com. "
            "Confira se o cookie está presente e dentro da validade."
        )
    return jar


def _resolver_link_compartilhado(url: str, jar: YoutubeDLCookieJar | None = None) -> str:
    """Resolve apenas redirecionamentos para posts ou shares do Instagram."""
    atual = normalizar_url_instagram(url)
    if not atual.startswith("https://www.instagram.com/share/"):
        return atual
    handlers = [_SemRedirecionamento()]
    if jar is not None:
        handlers.append(HTTPCookieProcessor(jar))
    opener = build_opener(*handlers)
    vistos = set()
    for _ in range(5):
        if atual in vistos:
            break
        vistos.add(atual)
        req = Request(atual, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html", "Accept-Language": "pt-BR,pt;q=0.9"})
        try:
            with opener.open(req, timeout=10) as resposta:
                # Não baixa o corpo da página: só precisamos do redirecionamento.
                destino = resposta.geturl()
                if destino != atual:
                    candidato = normalizar_url_instagram(destino)
                    if not candidato.startswith("https://www.instagram.com/share/"):
                        return candidato
                break
        except HTTPError as exc:
            headers = exc.headers or {}
            location = headers.get("Location")
            codigo = exc.code
            exc.close()
            if codigo == 429:
                raise InstagramRateLimitError(headers.get("Retry-After"), "compartilhamento") from exc
            if codigo not in (301, 302, 303, 307, 308) or not location:
                break
            try:
                candidato = normalizar_url_instagram(urljoin(atual, location))
            except InstagramImportError:
                break
            if not candidato.startswith("https://www.instagram.com/share/"):
                return candidato
            atual = candidato
        except (URLError, TimeoutError, OSError):
            break
    raise InstagramImportError(
        "O link de compartilhamento é válido, mas o Instagram não revelou a URL do vídeo. "
        "Abra o link no navegador e copie a URL final (/reel/ ou /p/), ou envie o MP4."
    )


def _erro_resposta_instagram_invalida(mensagem: str) -> bool:
    """Identifica falha de API/resposta vazia sem culpar um link válido."""
    texto = mensagem.lower()
    return any(sinal in texto for sinal in (
        "failed to parse json",
        "jsondecodeerror",
        "empty media response",
    ))


def _erro_pede_autenticacao(mensagem: str) -> bool:
    texto = mensagem.lower()
    sinais = (
        "login",
        "log in",
        "cookies",
        "authentication",
        "main webpage is locked behind the login page",
        "requested content is not available",
        "http error 401",
        "401: unauthorized",
        "http error 403",
        "403: forbidden",
    )
    return any(sinal in texto for sinal in sinais)


def _detalhe(mensagem: str) -> str:
    """Trecho final da mensagem real do yt-dlp, sem códigos de cor ANSI."""
    limpa = re.sub(r"\x1b\[[0-9;]*m", "", mensagem or "").strip()
    return limpa[-300:]


def _opcoes_yt_dlp(
    template: str,
    limite_bytes: int,
    limite_mb: int,
    cookiefile: str | None,
    usar_impersonate: bool = True,
) -> dict:
    def rejeitar_grande(info, *, incomplete=False):
        del incomplete
        tamanho = info.get("filesize") or info.get("filesize_approx")
        if tamanho and tamanho > limite_bytes:
            return f"O vídeo ultrapassa o limite de {limite_mb} MB."
        return None

    opcoes = {
        "outtmpl": template,
        # Fallbacks amplos: se o Instagram mudar os formatos, não falha por
        # "Requested format is not available".
        "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": False,
        "socket_timeout": 35,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "match_filter": rejeitar_grande,
        "restrictfilenames": True,
        "cachedir": False,
        # Sem User-Agent fixo: um UA que não bate com a impressão digital TLS
        # é sinal clássico de bot. O yt-dlp/curl-cffi cuida disso.
        "http_headers": {
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    }

    if usar_impersonate and _TEM_IMPERSONATE:
        opcoes["impersonate"] = ImpersonateTarget("chrome")

    if cookiefile:
        opcoes["cookiefile"] = cookiefile

    if os.environ.get("INSTAGRAM_FORCE_IPV4", "").strip() == "1":
        opcoes["source_address"] = "0.0.0.0"

    return opcoes


def _executar_download(
    url: str,
    template: str,
    limite_bytes: int,
    limite_mb: int,
    cookiefile: str | None,
) -> dict:
    def _rodar(usar_impersonate: bool) -> dict:
        opcoes = _opcoes_yt_dlp(
            template=template,
            limite_bytes=limite_bytes,
            limite_mb=limite_mb,
            cookiefile=cookiefile,
            usar_impersonate=usar_impersonate,
        )
        with _InstagramDL(opcoes) as ydl:
            try:
                return ydl.extract_info(url, download=True)
            except yt_dlp.utils.DownloadError as exc:
                # Alguns downloads só repassam o erro como texto.
                if re.search(r"http(?:\s*error)?\s+429\b|too many requests", str(exc), re.I):
                    raise InstagramRateLimitError() from exc
                raise

    if not _TEM_IMPERSONATE:
        return _rodar(False)

    try:
        return _rodar(True)
    except InstagramImportError:
        raise
    except Exception as exc:
        # Algumas respostas do Instagram falham apenas com determinada
        # impressão digital TLS. Tenta o transporte padrão UMA vez também
        # para respostas vazias/JSON inválido, sem trocar cookies ou URL.
        motivo = str(exc).lower()
        if ("impersonat" in motivo
                or _erro_resposta_instagram_invalida(motivo)):
            try:
                return _rodar(False)
            except InstagramImportError:
                raise
            except Exception as erro_fallback:
                # Preserva erro mais útil se o fallback também falhar.
                if _erro_resposta_instagram_invalida(motivo) and not _erro_resposta_instagram_invalida(str(erro_fallback)):
                    raise exc from erro_fallback
                raise
        raise


def baixar_video_instagram(
    url: str,
    pasta_destino: str,
    identificador: str,
    limite_mb: int = 200,
) -> tuple[str, str]:
    """Baixa um Reels e retorna (caminho_do_arquivo, nome_para_download)."""
    url_limpa = normalizar_url_instagram(url)
    pasta = Path(pasta_destino)
    pasta.mkdir(parents=True, exist_ok=True)

    prefixo = pasta / f"{identificador}_instagram"
    template = str(prefixo) + ".%(ext)s"
    limite_bytes = int(limite_mb) * 1024 * 1024
    cookiefile: str | None = None
    info: dict | None = None

    try:
        # Evita solicitar posts anonimamente quando há uma sessão configurada.
        cookiefile = _criar_arquivo_cookies_temporario()
        jar = _ler_sessao(cookiefile) if cookiefile else None
        url_limpa = _resolver_link_compartilhado(url_limpa, jar)
        try:
            info = _executar_download(
                url_limpa, template, limite_bytes, limite_mb, cookiefile=cookiefile
            )
        except yt_dlp.utils.DownloadError as erro:
            mensagem = str(erro)
            if "limite" in mensagem.lower() or "too large" in mensagem.lower():
                raise InstagramImportError(
                    f"O vídeo ultrapassa o limite de {limite_mb} MB."
                ) from erro
            if _erro_resposta_instagram_invalida(mensagem):
                if cookiefile:
                    raise InstagramImportError(
                        "O Instagram devolveu dados vazios ou inválidos para o importador. "
                        "Isso pode ser uma mudança na API, bloqueio do IP do Railway "
                        "ou cookies de sessão vencidos. Verifique/renove os cookies "
                        "e tente novamente mais tarde. Se persistir, baixe o MP4 "
                        "por um método autorizado e envie o arquivo diretamente. "
                        f"Detalhe técnico: {_detalhe(mensagem)}"
                    ) from erro
                raise InstagramImportError(
                    "O Instagram não retornou dados válidos para importar este Reels. "
                    "Tente configurar INSTAGRAM_COOKIES_B64 com cookies válidos "
                    "da sua conta no Railway. A falha também pode ser uma mudança "
                    "na API ou bloqueio temporário do IP. Como alternativa, "
                    "importe o arquivo MP4 diretamente. "
                    f"Detalhe técnico: {_detalhe(mensagem)}"
                ) from erro
            if _erro_pede_autenticacao(mensagem):
                if cookiefile:
                    raise InstagramImportError(
                        "O Instagram recusou a sessão enviada pelo Railway. "
                        "O cookie sessionid está presente, mas pode ter expirado ou sido bloqueado, "
                        "ou o IP do servidor pode estar limitado. Atualize os cookies e tente novamente mais tarde. "
                        f"Detalhe: {_detalhe(mensagem)}"
                    ) from erro
                raise InstagramImportError(
                    "O Instagram exige autenticação para esse download. "
                    "Configure INSTAGRAM_COOKIES_B64 com os cookies de uma sessão ativa. "
                    f"Detalhe: {_detalhe(mensagem)}"
                ) from erro
            raise InstagramImportError(
                "Não foi possível importar esse Reels. Confirme o link e tente novamente. "
                f"Detalhe: {_detalhe(mensagem)}"
            ) from erro

        titulo = ((info or {}).get("title") or (info or {}).get("id") or "reel_instagram").strip()

    finally:
        if cookiefile:
            try:
                os.remove(cookiefile)
            except OSError:
                pass

    candidatos = sorted(pasta.glob(f"{identificador}_instagram.*"))
    arquivo = next((p for p in candidatos if p.suffix.lower() == ".mp4"), None)
    if arquivo is None:
        arquivo = next(
            (
                p
                for p in candidatos
                if p.is_file() and p.suffix.lower() not in {".part", ".ytdl"}
            ),
            None,
        )

    if arquivo is None or not arquivo.exists():
        raise InstagramImportError(
            "O download terminou, mas o arquivo de vídeo não foi encontrado."
        )

    if arquivo.stat().st_size > limite_bytes:
        try:
            arquivo.unlink()
        except OSError:
            pass
        raise InstagramImportError(
            f"O vídeo ultrapassa o limite de {limite_mb} MB."
        )

    nome = re.sub(r"[^A-Za-z0-9._-]+", "_", titulo).strip("._")[:80]
    nome = nome or "reel_instagram"
    return str(arquivo), f"{nome}.mp4"
