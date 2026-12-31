"""Camada de rede do PinLocal: todo acesso ao Pinterest passa por aqui.

Objetivo: nunca ser bloqueado e nunca travar esperando. Como:

* Ritmo por servidor: a API (www.pinterest.com) é tratada com muito cuidado (1 pedido por vez,
  intervalo de ~2-3 s com variação aleatória, pausas "humanas" de vez em quando); as imagens e
  vídeos (i.pinimg.com / v1.pinimg.com, que são CDN) podem ir bem mais rápido.
* Intervalo adaptativo (AIMD): se o Pinterest responde 429/403/página de captcha, o intervalo dobra;
  a cada sucesso ele volta devagar pro normal.
* Cota por hora e por dia: o trabalho em segundo plano só usa parte dela; o que você pede tem prioridade.
* Disjuntor (circuit breaker): vários bloqueios seguidos => pausa total daquele servidor por um tempo
  que cresce (1 min, 2 min, 4 min... até 30 min). Durante a pausa, nada é enviado e o app avisa na hora
  em vez de ficar tentando (insistir é o que leva a bloqueio de IP). A pausa sobrevive a reinícios.
* Retentativas com espera exponencial + aleatoriedade ("full jitter") pra falhas passageiras
  (timeout, conexão caída, 5xx), respeitando Retry-After; prazo total por pedido pra nunca travar a tela.
* Conexões reaproveitadas (keep-alive), timeouts separados de conexão e de leitura, gzip,
  downloads em pedaços com retomada (Range) quando a conexão cai no meio.
* Perfil de navegador coerente (User-Agent + cabeçalhos sec-ch-ua/sec-fetch combinando), trocado
  só quando há bloqueio. Cookies: só os anônimos de visitante, guardados só na memória; nunca sua conta.
* Cache curto de respostas da API pra não repetir o mesmo pedido.
"""
import contextlib
import gzip
import http.client
import json
import os
import random
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
import zlib
from collections import OrderedDict, deque

# ----------------------------------------------------------- perfis de navegador

PROFILES = [
    {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36",
     "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
     "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"'},
    {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
     "sec-ch-ua": '"Microsoft Edge";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
     "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"'},
    {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36",
     "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
     "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"macOS"'},
    {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"},
]
LANG = "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7"


class Blocked(Exception):
    """O Pinterest pediu pausa (ou a cota acabou). retry_in = segundos até poder tentar de novo."""

    def __init__(self, msg, retry_in=0):
        super().__init__(msg)
        self.retry_in = retry_in


class HTTPError(Exception):
    def __init__(self, status, url):
        super().__init__(f"HTTP {status} em {url[:120]}")
        self.status = status


# ------------------------------------------------------------- política por host

class Policy:
    def __init__(self, interval, jitter, concurrency, per_hour, per_day, connect, read,
                 max_interval=60.0, bg_share=0.7, human_pause=0.0):
        self.interval, self.jitter, self.concurrency = interval, jitter, concurrency
        self.per_hour, self.per_day = per_hour, per_day
        self.connect, self.read = connect, read
        self.max_interval, self.bg_share, self.human_pause = max_interval, bg_share, human_pause


API_HOST = "www.pinterest.com"
POLICIES = {
    API_HOST: Policy(interval=2.0, jitter=1.2, concurrency=1, per_hour=450, per_day=3500,
                     connect=8, read=20, max_interval=20.0, bg_share=0.7, human_pause=0.06),
    "www.reddit.com": Policy(interval=2.0, jitter=1.0, concurrency=1, per_hour=500, per_day=4000,
                             connect=8, read=20, max_interval=30.0, bg_share=0.7),
    "cdn": Policy(interval=0.12, jitter=0.15, concurrency=4, per_hour=8000, per_day=60000,
                  connect=6, read=25, max_interval=10.0, bg_share=0.9),
}


def _site(key):
    return "O Reddit" if "reddit" in key else "O Pinterest"


def policy_key(host):
    if host.endswith("pinterest.com"):
        return API_HOST
    return "www.reddit.com" if host.endswith("reddit.com") else "cdn"


# --------------------------------------------------------------- prioridade

_tl = threading.local()


@contextlib.contextmanager
def background():
    """Tudo dentro deste bloco (na thread atual) é trabalho de fundo: cede a vez e usa menos cota."""
    old = getattr(_tl, "bg", False)
    _tl.bg = True
    try:
        yield
    finally:
        _tl.bg = old


def is_bg():
    return getattr(_tl, "bg", False)


# ------------------------------------------------------------------ limitador

class Limiter:
    def __init__(self, key, pol):
        self.key, self.pol = key, pol
        self.cond = threading.Condition()
        self.next_at = 0.0
        self.bg_at = 0.0                     # o descanso extra do trabalho de fundo só vale pra ele mesmo
        self.cur = pol.interval              # intervalo atual (adaptativo)
        self.active = 0
        self.fg_waiting = 0
        self.hour, self.day = deque(), deque()

    def _quota_wait(self, bg, now):
        for dq, span in ((self.hour, 3600), (self.day, 86400)):
            while dq and dq[0] < now - span:
                dq.popleft()
        lim_h = self.pol.per_hour * (self.pol.bg_share if bg else 1)
        lim_d = self.pol.per_day * (self.pol.bg_share if bg else 1)
        wait = 0.0
        if len(self.hour) >= lim_h:
            wait = max(wait, self.hour[0] + 3600 - now)
        if len(self.day) >= lim_d:
            wait = max(wait, self.day[0] + 86400 - now)
        return wait

    def acquire(self, deadline):
        bg = is_bg()
        with self.cond:
            if not bg:
                self.fg_waiting += 1
            try:
                while True:
                    now = time.time()
                    q = self._quota_wait(bg, now)
                    if q > 0:
                        raise Blocked(f"Limite de pedidos ao {_site(self.key)[2:]} atingido por agora "
                                      "(proteção contra bloqueio).", q)
                    gap = (max(self.next_at, self.bg_at) if bg else self.next_at) - now
                    busy = self.active >= self.pol.concurrency
                    yield_to_fg = bg and self.fg_waiting > 0
                    if gap <= 0 and not busy and not yield_to_fg:
                        break
                    if now + max(gap, 0) > deadline:
                        raise TimeoutError(f"fila de pedidos ao {_site(self.key)[2:]} está longa; tente de novo")
                    self.cond.wait(timeout=min(max(gap, 0.05), 1.0) if gap > 0 else 0.5)
                self.active += 1
                step = self.cur + random.uniform(0, self.pol.jitter)
                self.next_at = time.time() + step
                if bg:
                    step *= 1.5                                   # fundo vai mais devagar
                    if random.random() < self.pol.human_pause:    # de vez em quando uma pausa "humana"
                        step += random.uniform(3, 9)
                    self.bg_at = time.time() + step
                self.hour.append(time.time())
                self.day.append(time.time())
            finally:
                if not bg:
                    self.fg_waiting -= 1
                self.cond.notify_all()

    def release(self):
        with self.cond:
            self.active -= 1
            self.cond.notify_all()

    def ok(self):
        with self.cond:
            self.cur = max(self.pol.interval, self.cur * 0.92)

    def after_pause(self):
        """A pausa do disjuntor já deu o descanso: volta num ritmo cauteloso (2x o normal), sem fila acumulada."""
        with self.cond:
            self.cur = min(self.pol.max_interval, self.pol.interval * 2)
            self.next_at = self.bg_at = 0.0
            self.cond.notify_all()

    def slow_down(self, retry_after=None):
        with self.cond:
            self.cur = min(self.pol.max_interval, self.cur * 2)
            pause = retry_after if retry_after else self.cur
            self.next_at = max(self.next_at, time.time() + pause)


# ------------------------------------------------------------------ disjuntor

class Breaker:
    BASE, MAX = 60.0, 1800.0
    BLOCK_TRIP, FAIL_TRIP = 3, 6

    def __init__(self, key):
        self.key = key
        self.lock = threading.Lock()
        self.blocks = 0
        self.fails = 0
        self.open_until = 0.0
        self.cooldown = self.BASE
        self.probing = False
        self.probe_at = 0.0

    def check(self):
        with self.lock:
            now = time.time()
            if now < self.open_until:
                site = "O Reddit" if "reddit" in self.key else "O Pinterest"
                raise Blocked(f"{site} pediu uma pausa; o PinLocal vai esperar antes de tentar de novo.",
                              self.open_until - now)
            if self.open_until:
                # meia-abertura: um pedido de teste passa; se ele sumir (erro estranho), outro tenta depois de 60 s
                if self.probing and now - self.probe_at < 60:
                    raise Blocked(f"Testando se {_site(self.key).lower()} já liberou…", 5)
                self.probing, self.probe_at = True, now

    def success(self):
        with self.lock:
            changed = bool(self.open_until)
            self.blocks = self.fails = 0
            self.open_until, self.probing, self.cooldown = 0.0, False, self.BASE
        if changed:
            _save_state()

    def failure(self, block):
        with self.lock:
            if block:
                self.blocks += 1
            else:
                self.fails += 1
            trip = self.probing or self.blocks >= self.BLOCK_TRIP or self.fails >= self.FAIL_TRIP
            if trip:
                self.open_until = time.time() + self.cooldown * random.uniform(0.9, 1.2)
                self.cooldown = min(self.MAX, self.cooldown * 2)
                self.blocks = self.fails = 0
                self.probing = False
        if trip:
            _limiters[self.key].after_pause()
            _save_state()
            if block:
                session.reset()     # outro perfil de navegador e cookies novos na volta
        return trip


# ------------------------------------------------------ sessão (perfil + cookies)

class Session:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.profile = random.choice(PROFILES)
            self.cookies = {}
            self.warmed = False

    def cookie_header(self):
        with self.lock:
            return "; ".join(f"{k}={v}" for k, v in self.cookies.items())

    def absorb(self, resp_headers):
        with self.lock:
            for h in resp_headers.get_all("Set-Cookie") or []:
                kv = h.split(";", 1)[0]
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    k = k.strip()
                    if k in ("csrftoken", "_pinterest_sess", "_auth", "_routing_id", "sessionFunnelEventLogged"):
                        if k == "_auth" and v.strip() != "0":
                            continue                       # nunca guarda nada de login
                        self.cookies[k] = v.strip()


session = Session()

# ------------------------------------------------------------ conexões keep-alive


class Pool:
    IDLE = 45.0

    def __init__(self):
        self.lock = threading.Lock()
        self.free = {}

    def get(self, host, pol):
        with self.lock:
            lst = self.free.get(host) or []
            while lst:
                conn, t = lst.pop()
                if time.time() - t < self.IDLE:
                    return conn
                conn.close()
        return self._new(host, pol)

    def put(self, host, conn):
        with self.lock:
            lst = self.free.setdefault(host, [])
            if len(lst) < 6:
                lst.append((conn, time.time()))
                return
        conn.close()

    @staticmethod
    def _new(host, pol):
        ctx = ssl.create_default_context()
        proxies = urllib.request.getproxies()
        proxy = proxies.get("https")
        if proxy and not urllib.request.proxy_bypass(host):
            p = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
            conn = http.client.HTTPSConnection(p.hostname, p.port or 8080, timeout=pol.connect, context=ctx)
            conn.set_tunnel(host, 443)
        else:
            conn = http.client.HTTPSConnection(host, 443, timeout=pol.connect, context=ctx)
        conn.connect()
        conn.sock.settimeout(pol.read)       # conectar tem um prazo; cada leitura tem outro
        return conn


pool = Pool()
_limiters = {k: Limiter(k, p) for k, p in POLICIES.items()}
_breakers = {k: Breaker(k) for k in POLICIES}

# ----------------------------------------------------------- estado persistente

_state_path = None


def configure(state_path):
    """Guarda/recupera a pausa do disjuntor e o ritmo atual entre reinícios do app."""
    global _state_path
    _state_path = state_path
    try:
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
        for k, v in st.items():
            if k in _breakers and v.get("open_until", 0) > time.time():
                _breakers[k].open_until = v["open_until"]
                _breakers[k].cooldown = v.get("cooldown", Breaker.BASE)
            if k in _limiters:
                _limiters[k].cur = min(POLICIES[k].max_interval, max(POLICIES[k].interval, v.get("interval", 0)))
    except (OSError, ValueError):
        pass


def _save_state():
    if not _state_path:
        return
    st = {k: {"open_until": b.open_until, "cooldown": b.cooldown, "interval": _limiters[k].cur}
          for k, b in _breakers.items()}
    try:
        tmp = _state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, _state_path)
    except OSError:
        pass


def status():
    """Resumo pro app: pausas ativas e ritmo atual."""
    now = time.time()
    out = {}
    for k in POLICIES:
        b, lim = _breakers[k], _limiters[k]
        out[k] = {"paused_for": max(0, round(b.open_until - now)), "interval": round(lim.cur, 2),
                  "last_hour": len(lim.hour), "hour_limit": POLICIES[k].per_hour}
    return out


def paused(host=API_HOST):
    return _breakers[policy_key(host)].open_until > time.time()

# ---------------------------------------------------------------------- cache


class TTLCache:
    def __init__(self, ttl, size):
        self.ttl, self.size = ttl, size
        self.d = OrderedDict()
        self.lock = threading.Lock()

    def get(self, k):
        with self.lock:
            v = self.d.get(k)
            if not v or v[0] < time.time():
                self.d.pop(k, None)
                return None
            self.d.move_to_end(k)
            return v[1]

    def put(self, k, val):
        with self.lock:
            self.d[k] = (time.time() + self.ttl, val)
            self.d.move_to_end(k)
            while len(self.d) > self.size:
                self.d.popitem(last=False)


_cache = TTLCache(ttl=600, size=300)

# --------------------------------------------------------------------- pedido

TRANSIENT = (socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException, ssl.SSLError, OSError)
REDIRECTS = (301, 302, 303, 307, 308)


def _retry_after(headers):
    v = (headers.get("Retry-After") or "").strip()
    if not v:
        return None
    if v.isdigit():
        return min(float(v), 600.0)
    try:
        from email.utils import parsedate_to_datetime
        return max(0.0, min(600.0, parsedate_to_datetime(v).timestamp() - time.time()))
    except (TypeError, ValueError):
        return None


def _decode(body, headers):
    enc = (headers.get("Content-Encoding") or "").lower()
    if enc == "gzip":
        return gzip.decompress(body)
    if enc == "deflate":
        try:
            return zlib.decompress(body)
        except zlib.error:
            return zlib.decompress(body, -zlib.MAX_WBITS)
    return body


def _headers(kind, host, referer):
    prof = session.profile
    h = {"User-Agent": prof["User-Agent"], "Accept-Language": LANG, "Accept-Encoding": "gzip, deflate",
         "Connection": "keep-alive"}
    chrome = "sec-ch-ua" in prof
    if chrome:
        h.update({k: v for k, v in prof.items() if k.startswith("sec-ch")})
    if kind == "api" and host.endswith("reddit.com"):
        # Reddit: a sessão (cookies) vem do reddit.py via extra_headers; nada do Pinterest vai junto.
        h.update({"Accept": "application/json, text/plain, */*", "Referer": referer or "https://www.reddit.com/",
                  "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"})
    elif kind == "api":
        h.update({"Accept": "application/json, text/javascript, */*, q=0.01",
                  "X-Requested-With": "XMLHttpRequest",
                  "Referer": referer or "https://www.pinterest.com/",
                  "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"})
        ck = session.cookie_header()
        if ck:
            h["Cookie"] = ck
            tok = session.cookies.get("csrftoken")
            if tok:
                h["X-CSRFToken"] = tok
    elif kind == "page":
        h.update({"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                  "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none",
                  "Upgrade-Insecure-Requests": "1"})
    else:  # imagem / vídeo do CDN
        video = kind == "video"
        h.update({"Accept": "*/*" if video else "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                  "Referer": "https://www.reddit.com/" if host.endswith(("redd.it", "reddit.com"))
                  else "https://www.pinterest.com/",
                  "Sec-Fetch-Dest": "video" if video else "image", "Sec-Fetch-Mode": "no-cors",
                  "Sec-Fetch-Site": "cross-site"})
        if video:
            h["Accept-Encoding"] = "identity"
    return h


def _looks_blocked(status, body, kind):
    if status in (429,):
        return True
    if status in (403, 503) and kind in ("api", "page"):
        return True
    if kind == "api" and status == 200 and body is not None:
        head = body[:200].lstrip().lower()
        if head.startswith(b"<"):            # página HTML (captcha/desafio) no lugar de JSON
            return True
    return False


class _Final(Exception):
    """Erro definitivo (4xx que não é bloqueio): não adianta tentar de novo."""

    def __init__(self, err):
        self.err = err


def _drop(tmp):
    if tmp and os.path.exists(tmp):
        os.remove(tmp)


def _once(url, kind, referer, extra_headers, pol, key, dest, tmp, got):
    """Um envio. Retorna (resultado, nova_url_se_redirecionou, bytes_gravados).
    Lança HTTPError (com .blocked/.retry_after) ou erros de rede."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    h = _headers(kind, host, referer)
    if extra_headers:
        h.update(extra_headers)
    if dest and got:
        h["Range"] = f"bytes={got}-"
    conn = pool.get(host, pol)
    try:
        conn.request("GET", path, headers=h)
        resp = conn.getresponse()
        if key == API_HOST:
            session.absorb(resp.headers)
        st = resp.status
        if st in REDIRECTS and resp.getheader("Location"):
            resp.read()
            return None, urllib.parse.urljoin(url, resp.getheader("Location")), got
        if dest and st in (200, 206):
            if st == 200:
                got = 0                       # servidor ignorou o Range: recomeça
            with open(tmp, "ab" if got else "wb") as f:
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
            total = resp.getheader("Content-Range", "").rpartition("/")[2]
            clen = resp.getheader("Content-Length")
            expect = int(total) if total.isdigit() else (int(clen) if clen and st == 200 else None)
            if expect is not None and got < expect:
                raise http.client.IncompleteRead(b"", expect - got)
            os.replace(tmp, dest)
            result = dest
        elif dest and st == 416 and got:      # já tinha baixado tudo
            resp.read()
            os.replace(tmp, dest)
            result = dest
        else:
            body = _decode(resp.read(), resp.headers)
            if _looks_blocked(st, body, kind) or st >= 500:
                e = HTTPError(st if st != 200 else 403, url)
                e.blocked = _looks_blocked(st, body, kind)
                e.retry_after = _retry_after(resp.headers)
                raise e
            if st >= 400:
                raise _Final(HTTPError(st, url))
            result = body
        if resp.will_close:
            conn.close()
        else:
            pool.put(host, conn)
        conn = None
        return result, None, got
    finally:
        if conn is not None:
            conn.close()


def request(url, kind="api", referer=None, extra_headers=None, dest=None, deadline=None, retries=None):
    """GET robusto. kind: 'api' / 'page' / 'image' (retorna bytes) ou 'video'.
    Com dest, grava o corpo no arquivo (retomando de onde parou se a conexão cair) e retorna o caminho."""
    bg = is_bg()
    key = policy_key(urllib.parse.urlsplit(url).hostname or "")
    pol, lim, brk = POLICIES[key], _limiters[key], _breakers[key]
    deadline = deadline or time.time() + (120 if bg else (300 if dest else 50))
    retries = retries if retries is not None else (2 if bg else 4)
    tmp = dest + ".part" if dest else None
    attempt, redirects = 0, 0
    while True:
        brk.check()
        lim.acquire(deadline)
        got = os.path.getsize(tmp) if tmp and os.path.exists(tmp) else 0   # retoma de onde a conexão caiu
        try:
            result, moved, got = _once(url, kind, referer, extra_headers, pol, key, dest, tmp, got)
        except _Final as f:
            lim.release()
            brk.success()                 # o servidor respondeu direito; só não tem o que pedimos
            _drop(tmp)
            raise f.err from None
        except (HTTPError,) + TRANSIENT as e:
            lim.release()
            blocked = getattr(e, "blocked", False)
            ra = getattr(e, "retry_after", None)
            if blocked:
                lim.slow_down(ra)
            attempt += 1
            if brk.failure(blocked):
                _drop(tmp)
                raise Blocked(f"{_site(key)} pediu uma pausa; o PinLocal vai esperar antes de tentar de novo.",
                              max(0.0, brk.open_until - time.time())) from e
            timeouts = isinstance(e, (socket.timeout, TimeoutError))
            if attempt > (min(retries, 2) if timeouts else retries):   # servidor lento: insistir só piora
                _drop(tmp)
                if timeouts:
                    raise TimeoutError(f"{_site(key).lower()} não respondeu a tempo ({attempt} tentativas)") from e
                raise
            # espera exponencial com "full jitter"; respeita Retry-After
            wait = random.uniform(0, min(30.0 if bg else 8.0, (2.0 if blocked else 0.6) * 2 ** attempt))
            wait = max(wait, ra or 0)
            if time.time() + wait + min(pol.read, 10) > deadline:   # não começa tentativa que estoura o prazo
                _drop(tmp)
                if blocked:
                    raise Blocked(f"{_site(key)} está limitando os pedidos; tente de novo daqui a pouco.", wait) from e
                raise TimeoutError(f"{_site(key).lower()} não respondeu a tempo ({type(e).__name__})") from e
            time.sleep(wait)
            continue
        lim.release()
        if moved:
            redirects += 1
            if redirects > 4:
                raise HTTPError(310, url)
            url = moved
            continue
        lim.ok()
        brk.success()
        return result


# ------------------------------------------------------------------- atalhos


def warm_up():
    """Visita a página inicial como um navegador antes do 1º pedido à API (pega cookies anônimos)."""
    if session.warmed:
        return
    session.warmed = True
    try:
        request("https://www.pinterest.com/", kind="page", retries=1)
    except Blocked:
        raise
    except Exception:
        pass   # sem cookies também funciona


def get_json(url, referer=None, extra_headers=None, cache=True):
    if cache:
        hit = _cache.get(url)
        if hit is not None:
            return hit
    warm_up()
    data = json.loads(request(url, kind="api", referer=referer, extra_headers=extra_headers))
    if cache:
        _cache.put(url, data)
    return data


def get_bytes(url, kind="image"):
    return request(url, kind=kind)


def download(url, dest, kind=None):
    kind = kind or ("video" if os.path.splitext(urllib.parse.urlsplit(url).path)[1].lower()
                    in (".mp4", ".m4v", ".webm", ".mov") else "image")
    return request(url, kind=kind, dest=dest)
