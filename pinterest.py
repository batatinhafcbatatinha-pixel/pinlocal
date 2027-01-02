"""Cliente deslogado do Pinterest (endpoints internos do site).

Nunca usa sua conta: só cookies anônimos de visitante, guardados na memória (ver net.py).
Toda a parte de ritmo, retentativas, pausas e timeouts fica em net.py.
Endpoints não oficiais podem mudar; se a busca parar de funcionar, é aqui que se ajusta.
"""
import json
import re
import urllib.parse

import net

def _get(resource, options, source_url, handler="www/search/[scope].js", cache=True):
    q = urllib.parse.urlencode({
        "source_url": source_url,
        "data": json.dumps({"options": options, "context": {}}, separators=(",", ":")),
    })
    return net.get_json(
        f"https://www.pinterest.com/resource/{resource}/get/?{q}",
        referer="https://www.pinterest.com" + source_url,
        extra_headers={"X-Pinterest-PWS-Handler": handler, "X-Pinterest-Source-Url": source_url,
                       "X-Pinterest-AppState": "active"},
        cache=cache,
    )


def _video_lists(p):
    """Todas as listas de vídeo do pin: vídeo normal e páginas de Idea Pin (story_pin_data)."""
    out = []
    vl = (p.get("videos") or {}).get("video_list")
    if isinstance(vl, dict):
        out.append(vl)
    sp = p.get("story_pin_data") or {}
    for page in sp.get("pages") or []:
        for b in (page or {}).get("blocks") or []:
            vl = ((b or {}).get("video") or {}).get("video_list")
            if isinstance(vl, dict):
                out.append(vl)
    return out


def _hls_to_mp4(url):
    # .../videos/iht/hls/ab/cd/ef/<hash>.m3u8  ->  .../videos/iht/expMp4/ab/cd/ef/<hash>_720w.mp4
    # É um palpite (o mais comum); quando não existe, find_video acha o endereço certo.
    m = re.match(r"(https://[^/]+/videos/[^/]+)/hls/(.+?)(?:_\w+)?\.m3u8", url or "")
    return f"{m.group(1)}/expMp4/{m.group(2)}_720w.mp4" if m else None


def _exists(url):
    # Do MP4 basta 1 byte. A lista HLS é pequena e vem comprimida: um pedaço dela não descomprime.
    part = {} if url.endswith(".m3u8") else {"Range": "bytes=0-0"}
    try:
        net.request(url, kind="video", extra_headers=part, retries=1)
        return True
    except net.HTTPError as e:
        if e.status in (403, 404, 410):      # é assim que o CDN diz "não tem esse arquivo"
            return False
        raise


def find_video(url):
    """Endereço que existe mesmo para o vídeo: MP4 de preferência, HLS se for o único. None se sumiu."""
    if _exists(url):
        return url
    m = re.match(r"(https://[^/]+/videos/[^/]+)/(?:720p|expMp4|hls)/(.+?)(?:_\w+)?\.(?:mp4|m3u8)$", url)
    if not m:
        return None
    base, name = m.groups()
    for u in (f"{base}/expMp4/{name}_720w.mp4", f"{base}/720p/{name}.mp4"):
        if u != url and _exists(u):
            return u
    hls = f"{base}/hls/{name}.m3u8"
    if hls == url or not _exists(hls):
        return None
    # A lista HLS diz em que larguras o vídeo foi gerado; às vezes uma delas também existe em MP4.
    widths = {int(w) for w in re.findall(r"_(\d+)w\.m3u8", net.get_bytes(hls, kind="video").decode("utf-8", "replace"))}
    for w in sorted(widths - {720}, reverse=True):
        u = f"{base}/expMp4/{name}_{w}w.mp4"
        if _exists(u):
            return u
    return hls


def video_url(p):
    """Melhor MP4 do pin (até 1080p), ou None. O navegador não toca HLS sozinho, então HLS vira MP4."""
    mp4s, hls = [], []
    for vl in _video_lists(p):
        for v in vl.values():
            u = (v or {}).get("url") or ""
            if ".mp4" in u:
                mp4s.append((v.get("width") or 0, u))
            elif ".m3u8" in u:
                hls.append(u)
    if mp4s:
        ok = [x for x in mp4s if x[0] <= 1080] or mp4s
        return max(ok)[1]
    for u in hls:
        m = _hls_to_mp4(u)
        if m:
            return m
    return None


def video_duration(p):
    """Duração do vídeo em segundos (o Pinterest manda em ms em cada item do video_list), ou None."""
    for vl in _video_lists(p):
        for v in vl.values():
            d = (v or {}).get("duration")
            if isinstance(d, (int, float)) and d > 0:
                return round(d / 1000)
    return None


def _is_video(p):
    if p.get("videos") or p.get("is_video") or _video_lists(p):
        return True
    sp = p.get("story_pin_data") or {}
    return any((b or {}).get("type") == "story_pin_video_block" or (b or {}).get("video")
               for page in sp.get("pages") or [] for b in (page or {}).get("blocks") or [])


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
    b = p.get("board") or {}
    board = {"id": str(b["id"]), "name": (b.get("name") or "").strip(), "url": b["url"]} \
        if isinstance(b, dict) and b.get("id") and b.get("url") else None
    pinner = p.get("pinner") or (b.get("owner") if isinstance(b, dict) else None) or {}
    pinner_name = (pinner.get("username") or pinner.get("id") or "") if isinstance(pinner, dict) else ""
    rc = p.get("reaction_counts") or {}
    reactions = sum(int(v) for v in rc.values() if isinstance(v, (int, float))) if isinstance(rc, dict) else 0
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
        "id": str(p.get("id") or ""),
        "video": video_url(p),          # MP4 tocável no navegador (None se não for vídeo / não veio na busca)
        "is_video": _is_video(p),
        "duration": video_duration(p),
        "board": board,
        "pinner": pinner_name,
        "reactions": reactions,
    }


_guides = {}   # query -> [guide_term, ...] (guias de busca relacionados do Pinterest)


def last_guides(query):
    return list(_guides.get(query, ()))


def search(query, bookmark=None, page_size=25):
    """Retorna (pins, próximo_bookmark). bookmark=None => fim dos resultados."""
    if query.startswith("board:"):
        _, _, rest = query.partition(":")
        bid, _, burl = rest.partition("|")
        return board_feed(bid, burl, bookmark=bookmark, page_size=page_size)
    opts = {"query": query, "scope": "pins", "rs": "typed", "page_size": page_size}
    if bookmark:
        opts["bookmarks"] = [bookmark]
    src = "/search/pins/?" + urllib.parse.urlencode({"q": query, "rs": "typed"})
    rr = _get("BaseSearchResource", opts, src)["resource_response"]
    data = rr.get("data") or {}
    if isinstance(data, dict) and data.get("rankedGuides"):
        gs = [g.get("term").strip().lower() for g in data["rankedGuides"] if isinstance(g, dict) and g.get("term")]
        if gs:
            _guides[query] = gs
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


def board_feed(board_id, board_url, bookmark=None, page_size=25):
    """Busca pins de um board específico do Pinterest (grafo pin -> board -> pins)."""
    if not board_id or not board_url:
        return [], None
    opts = {"board_id": str(board_id), "board_url": board_url, "page_size": page_size}
    if bookmark:
        opts["bookmarks"] = [bookmark]
    rr = _get("BoardFeedResource", opts, board_url, handler="www/[username]/[slug].js")["resource_response"]
    results = rr.get("data") or []
    pins = []
    for x in results if isinstance(results, list) else []:
        if isinstance(x, dict) and x.get("type") == "pin":
            c = _clean(x)
            if c and not c["promoted"]:
                pins.append(c)
    nxt = rr.get("bookmark")
    if not nxt or nxt == "-end-" or not pins:
        nxt = None
    return pins, nxt


def pin_video(pin_id):
    """A busca às vezes não traz a URL do vídeo; aqui pega o pin completo e extrai o MP4."""
    if not pin_id:
        return None
    rr = _get("PinResource", {"id": pin_id, "field_set_key": "detailed"}, f"/pin/{pin_id}/",
              handler="www/pin/[id].js")["resource_response"]
    data = rr.get("data") or {}
    return video_url(data) if isinstance(data, dict) else None


def download(url, dest_path):
    """Baixa imagem/vídeo do CDN com retomada se a conexão cair (ver net.request)."""
    net.download(url, dest_path)
