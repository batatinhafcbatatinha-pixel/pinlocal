"""Cliente deslogado do Pinterest (endpoints internos do site).

Nunca usa cookies nem conta: sua conta do Pinterest fica fora disso.
Endpoints não oficiais podem mudar; se a busca parar de funcionar, é aqui que se ajusta.
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
MIN_INTERVAL = 2.0  # segundos entre requisições ao Pinterest (pra não ser bloqueado por IP)

_lock = threading.Lock()
_last = 0.0


def _throttle():
    global _last
    with _lock:
        wait = _last + MIN_INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        _last = time.time()


def _get(resource, options, source_url):
    _throttle()
    q = urllib.parse.urlencode({
        "source_url": source_url,
        "data": json.dumps({"options": options, "context": {}}),
    })
    req = urllib.request.Request(
        f"https://www.pinterest.com/resource/{resource}/get/?{q}",
        headers={
            "User-Agent": UA,
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-Pinterest-PWS-Handler": "www/search/[scope].js",
        },
    )
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)


def _clean(p):
    imgs = p.get("images") or {}
    thumb = (imgs.get("474x") or imgs.get("236x") or {}).get("url")
    big = (imgs.get("orig") or imgs.get("736x") or {}).get("url") or thumb
    sig = p.get("image_signature")
    if not sig or not thumb:
        return None
    size = imgs.get("474x") or imgs.get("236x") or {}
    ann = ((p.get("pin_join") or {}).get("visual_annotation")) or []
    title = (p.get("grid_title") or p.get("title") or "").strip()
    if re.fullmatch(r"[0-9a-fA-F-]{16,}|IMG_?\d+|\d+", title):  # nomes de arquivo, não títulos
        title = ""
    return {
        "sig": sig,
        "title": title,
        "description": (p.get("description") or "").strip()[:500],
        "alt": p.get("auto_alt_text") or p.get("seo_alt_text") or "",
        "thumb": thumb,
        "image": big,
        "link": p.get("link") or "",
        "color": p.get("dominant_color") or "#ddd",
        "w": size.get("width") or 236,
        "h": size.get("height") or 300,
        "annotations": [a.strip().lower() for a in ann if a and a.strip()],
        "promoted": bool(p.get("is_promoted")),
    }


def search(query, bookmark=None, page_size=25):
    """Retorna (pins, próximo_bookmark). bookmark=None => fim dos resultados."""
    opts = {"query": query, "scope": "pins", "rs": "typed", "page_size": page_size}
    if bookmark:
        opts["bookmarks"] = [bookmark]
    src = "/search/pins/?" + urllib.parse.urlencode({"q": query, "rs": "typed"})
    rr = _get("BaseSearchResource", opts, src)["resource_response"]
    data = rr.get("data") or {}
    results = data.get("results", []) if isinstance(data, dict) else data
    pins = []
    for x in results or []:
        if x.get("type") == "pin":
            c = _clean(x)
            if c and not c["promoted"]:
                pins.append(c)
    nxt = rr.get("bookmark")
    if not nxt or nxt == "-end-" or not pins:
        nxt = None
    return pins, nxt


def download(url, dest_path):
    _throttle()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://www.pinterest.com/"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest_path, "wb") as f:
        f.write(r.read())
