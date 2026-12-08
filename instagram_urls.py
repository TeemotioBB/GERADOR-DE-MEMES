"""Validação compartilhada de URLs públicas de publicações do Instagram."""
import re
from urllib.parse import urlsplit

_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
_PATH = re.compile(r"^/(?:[A-Za-z0-9_.]+/)?(reel|reels|p)/([A-Za-z0-9_-]+)/?$", re.I)
_SHARE = re.compile(r"^/share(?:/(reel|reels|p))?/([A-Za-z0-9_-]+)/?$", re.I)

class InstagramURLInvalid(ValueError):
    pass


def normalizar_url_instagram(url: str) -> str:
    url = (url or "").strip().rstrip("),.;")
    if not url or len(url) > 2048:
        raise InstagramURLInvalid("Cole o link de um Reels ou publicação do Instagram.")
    if re.match(r"^(?:(?:www|m)\.)?instagram\.com/", url, re.I):
        url = "https://" + url
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme.lower() not in {"http", "https"} or host not in _HOSTS
                or parsed.username is not None or parsed.password is not None
                or parsed.port is not None):
            raise ValueError()
    except ValueError as exc:
        raise InstagramURLInvalid("Use um link válido do Instagram.") from exc
    share = _SHARE.fullmatch(parsed.path)
    if share:
        tipo, codigo = share.groups()
        prefixo = f"/share/{tipo.lower()}" if tipo else "/share"
        return f"https://www.instagram.com{prefixo}/{codigo}/"
    match = _PATH.fullmatch(parsed.path)
    if not match:
        raise InstagramURLInvalid("Use o link de um Reels ou publicação específica, não o link do perfil ou feed.")
    tipo, codigo = match.groups()
    tipo = "p" if tipo.lower() == "p" else "reel"
    return f"https://www.instagram.com/{tipo}/{codigo}/"
