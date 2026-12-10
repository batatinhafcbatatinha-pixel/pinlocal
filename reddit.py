"""Reddit como fonte de pins, com a sessão do seu Chrome (perfil Batatinha).

O Chrome guarda os cookies criptografados só pra ele, então quem os entrega é a extensão em
chrome-extension/: ela lê os cookies do reddit.com pela API do Chrome e manda pro PinLocal
(POST /api/reddit/cookies, só aceito do próprio PC). Ficam em data/reddit-cookies.json.

Buscas que viram Reddit:
  r/nome        -> posts em alta do subreddit; quando acabam, os mais votados de todos os tempos
  reddit:tag    -> o feed usa isso com as SUAS tags: a tag vira os subreddits mais relevantes
                   (busca de subreddits, guardada por 7 dias) e os posts deles entram no ranking normal
(Buscar posts por texto não dá: a API recusa busca de posts com o token do site, só a de subreddits.)

SÓ LEITURA: daqui só saem GETs de listagem e de busca de subreddit (net.request só faz GET).
Nada é postado, votado, inscrito ou criado na sua conta.
Os pedidos vão pro oauth.reddit.com (a API oficial) com o token da sua sessão (cookie token_v2,
válido ~24 h; a extensão renova). O www.reddit.com barra quem não é navegador mesmo logado.
O ritmo, as retentativas e as pausas ficam em net.py (política própria pro reddit.com).
"""
import base64
import json
import os
import re
import threading
import time
import urllib.parse

import net

_lock = threading.Lock()
_state = {"path": None, "cookies": {}, "updated": 0.0}
_subs = {"path": None, "map": {}}     # tag -> {"subs": [...], "t": quando}

QUERY = re.compile(r"r/([A-Za-z0-9_]{2,21})")
TAG_PREFIX = "reddit:"
SUBS_PER_TAG = 3
MIN_SUBSCRIBERS = 1000
SUBS_TTL = 7 * 86400
# Post de propaganda ("conteúdo completo, link nos comentários", nome escrito com números pra fugir
# de filtro): não é foto de verdade, é isca. Some do feed.
SPAM = re.compile(r"link (?:nos|in(?: the)?) coment|link in (?:the )?comments|conte[uú]do completo|"
                  r"full (?:video|content|set) (?:in|link)|onlyfans\.com|\bof link\b", re.I)
LEET_NAME = re.compile(r"\b[a-z]+[0-9][a-z0-9]*[0-9][a-z]*\b", re.I)   # "L3tici4", "C4mil4"


def _spam(d):
    t = f"{d.get('title') or ''} {d.get('selftext') or ''}"
    return bool(SPAM.search(t)) or len(LEET_NAME.findall(d.get("title") or "")) >= 2
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif")
THUMB_W = 320          # largura da miniatura usada na grade e no vetor visual
GALLERY_MAX = 5        # fotos por galeria (senão um post de 20 fotos enche o feed sozinho)
LISTINGS = ("hot", "top")   # em alta; depois os mais votados de sempre
SESSION_COOKIES = ("token_v2",)
API = "https://oauth.reddit.com"


class NotLoggedIn(RuntimeError):
    pass


def configure(data_dir):
    _state["path"] = os.path.join(data_dir, "reddit-cookies.json")
    _subs["path"] = os.path.join(data_dir, "reddit-subs.json")
    try:
        with open(_subs["path"], encoding="utf-8") as f:
            _subs["map"] = json.load(f)
    except (OSError, ValueError):
        pass
    try:
        with open(_state["path"], encoding="utf-8") as f:
            d = json.load(f)
        _state["cookies"], _state["updated"] = dict(d.get("cookies") or {}), float(d.get("updated") or 0)
    except (OSError, ValueError):
        pass


def set_cookies(items):
    """items: [{name, value, domain}] vindos da extensão. Guarda só os do reddit.com."""
    ck = {}
    for c in items or []:
        name, value, domain = str(c.get("name") or ""), str(c.get("value") or ""), str(c.get("domain") or "")
        if name and value and domain.lstrip(".").endswith("reddit.com"):
            ck[name] = value
    if not any(n in ck for n in SESSION_COOKIES):
        return False
    with _lock:
        _state["cookies"], _state["updated"] = ck, time.time()
        if _state["path"]:
            tmp = _state["path"] + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"cookies": ck, "updated": _state["updated"]}, f)
            os.replace(tmp, _state["path"])
    return True


def _token_exp(tok):
    try:
        return float(json.loads(base64.urlsafe_b64decode(tok.split(".")[1] + "==")).get("exp") or 0)
    except (ValueError, IndexError):
        return 0.0


def status():
    exp = _token_exp(_state["cookies"].get("token_v2", ""))
    return {"connected": exp > time.time(), "expires": exp, "updated": _state["updated"]}


def is_query(q):
    q = (q or "").strip()
    return bool(QUERY.fullmatch(q)) or (q.startswith(TAG_PREFIX) and len(q) > len(TAG_PREFIX))


def connected():
    return status()["connected"]


READ_ONLY = re.compile(r"/subreddits/search|/r/[A-Za-z0-9_]{2,21}/(?:hot|top)")


def _api_json(path, params, referer="https://www.reddit.com/"):
    if not READ_ONLY.fullmatch(path):     # trava: nenhum outro endpoint da conta é chamado
        raise ValueError(f"endpoint do Reddit não permitido: {path}")
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    raw = net.request(url, kind="api", referer=referer, extra_headers={"Authorization": _auth_header()})
    try:
        return json.loads(raw)
    except ValueError:
        raise NotLoggedIn("o Reddit respondeu uma página em vez de JSON (sessão vencida?)") from None


def subs_for(tag):
    """Os subreddits que mais combinam com a tag (busca de subreddits do Reddit), com cache de 7 dias.
    Primeiro os que têm todas as palavras da tag no nome (r/KylieJenner pra "kylie jenner")."""
    tag = tag.strip().lower()
    hit = _subs["map"].get(tag)
    if hit and time.time() - hit["t"] < SUBS_TTL:
        return hit["subs"]
    data = _api_json("/subreddits/search", {"q": tag, "limit": 15, "include_over_18": "on", "raw_json": 1})
    words = re.findall(r"[a-z0-9]+", tag)
    found = []
    for ch in (data.get("data") or {}).get("children") or []:
        d = ch.get("data") or {}
        name = d.get("display_name") or ""
        if (not name or d.get("quarantine") or d.get("subreddit_type") != "public"
                or (d.get("subscribers") or 0) < MIN_SUBSCRIBERS or "snark" in name.lower()):
            continue
        found.append((0 if all(w in name.lower() for w in words) else 1, len(found), name))
    subs = [n for _, _, n in sorted(found)][:SUBS_PER_TAG]
    with _lock:
        _subs["map"][tag] = {"subs": subs, "t": time.time()}
        if _subs["path"]:
            tmp = _subs["path"] + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_subs["map"], f, ensure_ascii=False)
            os.replace(tmp, _subs["path"])
    return subs


def _auth_header():
    tok = _state["cookies"].get("token_v2", "")
    if not tok:
        raise NotLoggedIn("Reddit sem sessão: abra o Chrome (perfil Batatinha) com a extensão do PinLocal "
                          "e entre no reddit.com uma vez.")
    if _token_exp(tok) < time.time():
        raise NotLoggedIn("a sessão do Reddit venceu: abra o Chrome (perfil Batatinha) pra extensão renovar.")
    return "Bearer " + tok


def _listing(query, listing, after):
    sub = QUERY.fullmatch(query.strip()).group(1)
    params = {"limit": 25, "raw_json": 1}   # ~o mesmo que uma página do Pinterest
    if listing == "top":
        params["t"] = "all"
    if after:
        params["after"] = after
    return f"/r/{sub}/{listing}", params, f"https://www.reddit.com/r/{sub}/"


def _pick(variants, want=THUMB_W):
    """Da lista [{u|url, x|width, y|height}], a menor com largura >= want (ou a maior que houver)."""
    norm = []
    for v in variants or []:
        u = v.get("u") or v.get("url") or v.get("gif")
        if u:
            norm.append((int(v.get("x") or v.get("width") or 0), int(v.get("y") or v.get("height") or 0), u))
    if not norm:
        return None
    norm.sort()
    return next((n for n in norm if n[0] >= want), norm[-1])


def _base(d, sig, thumb, image, w, h, video=None, duration=None):
    sub = d.get("subreddit") or ""
    ann = ["r/" + sub.lower()] if sub else []
    flair = (d.get("link_flair_text") or "").strip().lower()
    if flair:
        ann.append(flair)
    return {
        "sig": sig,
        "title": (d.get("title") or "").strip(),
        "description": (d.get("selftext") or "").strip()[:500],
        "alt": "",
        "thumb": thumb,
        "image": image or thumb,
        "link": "https://www.reddit.com" + (d.get("permalink") or ""),
        "color": "#ddd",
        "w": w or 320,
        "h": h or 400,
        "annotations": ann,
        "promoted": False,
        "id": d.get("name") or "",
        "video": video,
        "is_video": bool(video),
        "duration": duration,
        "source": "reddit",
        "pinner": d.get("author") or "",
        "reactions": int(d.get("score") or 0),
    }


def _clean(d):
    """Um post -> lista de pins (galeria vira um pin por foto). Posts sem imagem/vídeo somem."""
    if d.get("stickied") or d.get("promoted") or d.get("removed_by_category") or _spam(d):
        return []
    pid = d.get("id")
    if not pid:
        return []
    out = []
    meta = d.get("media_metadata") or {}
    if d.get("is_gallery") and meta:
        order = [it.get("media_id") for it in ((d.get("gallery_data") or {}).get("items") or [])] or list(meta)
        for k, mid in enumerate(order[:GALLERY_MAX]):
            md = meta.get(mid) or {}
            if md.get("status") != "valid":
                continue
            src = md.get("s") or {}
            th = _pick(md.get("p")) or _pick([src])
            if not th:
                continue
            video = src.get("mp4") if md.get("e") == "AnimatedImage" else None
            out.append(_base(d, f"rd_{pid}" + (f"_{k}" if k else ""), th[2], src.get("u") or src.get("gif"),
                             th[0], th[1], video))
        return out
    prev = ((d.get("preview") or {}).get("images") or [{}])[0]
    th = _pick(prev.get("resolutions")) or _pick([prev.get("source") or {}])
    rv = ((d.get("secure_media") or d.get("media") or {}).get("reddit_video")) \
        or (d.get("preview") or {}).get("reddit_video_preview")
    if rv and rv.get("fallback_url") and th:
        # fallback_url é o MP4 que o navegador toca direto (o Reddit manda o som num arquivo à parte).
        return [_base(d, f"rd_{pid}", th[2], (prev.get("source") or {}).get("url"), th[0], th[1],
                      rv["fallback_url"], rv.get("duration") or None)]
    url = d.get("url_overridden_by_dest") or d.get("url") or ""
    is_img = d.get("post_hint") == "image" or urllib.parse.urlsplit(url).path.lower().endswith(IMG_EXT)
    if is_img and th:
        return [_base(d, f"rd_{pid}", th[2], url, th[0], th[1])]
    return []


def search(query, cursor=None):
    """Mesmo contrato do pinterest.search: (pins, próximo_cursor). cursor None => acabou.
    r/nome: cursor "listagem:after" (ex.: "hot:t3_abc"); no fim da hot, segue pela top.
    reddit:tag: cursor "i|listagem:after", i = qual dos subreddits da tag; no fim de um, vai pro próximo."""
    query = query.strip()
    if query.startswith(TAG_PREFIX):
        subs = subs_for(query[len(TAG_PREFIX):])
        i, _, inner = (cursor or "0|").partition("|")
        i = int(i) if i.isdigit() else 0
        if i >= len(subs):
            return [], None
        pins, nxt = search("r/" + subs[i], inner or None)
        if nxt:
            return pins, f"{i}|{nxt}"
        return pins, (f"{i + 1}|" if i + 1 < len(subs) else None)
    listing, _, after = (cursor or "hot:").partition(":")
    if listing not in LISTINGS:
        listing, after = "hot", ""
    path, params, referer = _listing(query, listing, after)
    data = _api_json(path, params, referer)
    data = (data or {}).get("data") or {}
    pins = []
    for ch in data.get("children") or []:
        if ch.get("kind") == "t3":
            pins += _clean(ch.get("data") or {})
    nxt = data.get("after") if data.get("children") else None
    if nxt:
        return pins, f"{listing}:{nxt}"
    i = LISTINGS.index(listing)
    return pins, (f"{LISTINGS[i + 1]}:" if i + 1 < len(LISTINGS) else None)
