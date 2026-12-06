"""PinLocal: um feed do Pinterest com curtidas, coleções e salvamentos 100% locais.

Rodar:  python server.py   (abre http://127.0.0.1:8765)
Só usa a biblioteca padrão do Python, então não precisa instalar nada.
"""
import json
import math
import os
import random
import re
import shutil
import sqlite3
import sys
import threading
import time
import traceback
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, unquote

import pinterest
import visual

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("PINLOCAL_DATA") or os.path.join(ROOT, "data")
COLL_DIR = os.path.join(DATA, "colecoes")
DB_PATH = os.path.join(DATA, "pinlocal.db")
STATIC = os.path.join(ROOT, "static")
PORT = int(os.environ.get("PINLOCAL_PORT") or 8765)

os.makedirs(COLL_DIR, exist_ok=True)
db_lock = threading.RLock()
fetch_lock = threading.Lock()

# ---------------------------------------------------------------- banco

SCHEMA = """
CREATE TABLE IF NOT EXISTS pins (
  sig TEXT PRIMARY KEY, data TEXT NOT NULL, query TEXT,
  status TEXT DEFAULT '',          -- '', 'liked', 'disliked'
  shown INTEGER DEFAULT 0, added REAL
);
CREATE TABLE IF NOT EXISTS terms (term TEXT PRIMARY KEY, weight REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS queries (
  query TEXT PRIMARY KEY, bookmark TEXT, exhausted INTEGER DEFAULT 0, last_used REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS interests (topic TEXT PRIMARY KEY, added REAL);
CREATE TABLE IF NOT EXISTS collections (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, created REAL);
CREATE TABLE IF NOT EXISTS saves (
  sig TEXT, collection_id INTEGER, file TEXT, saved_at REAL, PRIMARY KEY (sig, collection_id)
);
"""


def db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c


with db() as _c:
    _c.executescript(SCHEMA)
    if "emb" not in [r[1] for r in _c.execute("PRAGMA table_info(pins)")]:
        _c.execute("ALTER TABLE pins ADD COLUMN emb BLOB")   # vetor visual (CLIP); b'' = falhou

# ---------------------------------------------------------- "algoritmo"
# Cada pin vem com "visual_annotation" (tags que o próprio Pinterest gera pra imagem).
# Curtir/salvar soma peso às tags e palavras do pin; "mostrar menos" subtrai.
# O feed busca no Pinterest usando as tags de maior peso + seus temas,
# e ordena os candidatos pela soma dos pesos das tags deles.

STOP = set("""a an and the of for with in on to by from at or is are this that your you my our
de da do das dos e o os as um uma para com em no na nos nas por que ideas idea inspiration
design style aesthetic""".split())
W_LIKE, W_SAVE, W_DISLIKE = 1.0, 2.0, -1.5
WORD_FACTOR = 0.35


def features(pin):
    phrases = set(pin.get("annotations") or [])
    words = set()
    text = [pin.get("title", ""), pin.get("alt", ""), (pin.get("description") or "")[:300]]
    for t in list(phrases) + text:
        for w in re.findall(r"[a-zà-ÿ]{3,}", t.lower()):
            if w not in STOP:
                words.add(w)
    return phrases, words


def bump(c, pin, delta):
    phrases, words = features(pin)
    for p in phrases:
        c.execute("INSERT INTO terms(term,weight) VALUES(?,?) ON CONFLICT(term) DO UPDATE SET weight=weight+?",
                  ("p:" + p, delta, delta))
    for w in words:
        d = delta * WORD_FACTOR
        c.execute("INSERT INTO terms(term,weight) VALUES(?,?) ON CONFLICT(term) DO UPDATE SET weight=weight+?",
                  ("w:" + w, d, d))


def load_weights(c):
    return {r["term"]: r["weight"] for r in c.execute("SELECT term, weight FROM terms")}


def score(pin, weights):
    phrases, words = features(pin)
    s = sum(weights.get("p:" + p, 0) for p in phrases)
    s += sum(weights.get("w:" + w, 0) for w in words)
    return s / math.sqrt(1 + len(phrases))


def pick_queries(c, k=2):
    """Escolhe as próximas buscas: seus temas + tags que você mais curte (com um pouco de aleatoriedade)."""
    cands = {}
    for r in c.execute("SELECT topic FROM interests"):
        cands[r["topic"]] = 3.0
    for r in c.execute("SELECT term, weight FROM terms WHERE term LIKE 'p:%' AND weight > 0 "
                       "ORDER BY weight DESC LIMIT 25"):
        cands[r["term"][2:]] = cands.get(r["term"][2:], 0) + r["weight"]
    top_words = [r["term"][2:] for r in c.execute(
        "SELECT term FROM terms WHERE term LIKE 'w:%' AND weight > 0 ORDER BY weight DESC LIMIT 12")]
    if len(top_words) >= 2 and random.random() < 0.3:  # exploração: mistura duas palavras fortes
        cands[" ".join(random.sample(top_words, 2))] = 1.5
    exhausted = {r["query"] for r in c.execute("SELECT query FROM queries WHERE exhausted=1")}
    cands = {q: w for q, w in cands.items() if q not in exhausted}
    chosen = []
    while cands and len(chosen) < k:
        qs, ws = zip(*cands.items())
        q = random.choices(qs, weights=[max(w, 0.1) for w in ws])[0]
        chosen.append(q)
        del cands[q]
    return chosen


def fetch_query(query):
    """Busca a próxima página de uma query e guarda os pins novos. Retorna os pins da página."""
    with db_lock, db() as c:
        row = c.execute("SELECT bookmark, exhausted FROM queries WHERE query=?", (query,)).fetchone()
    if row and row["exhausted"]:
        return []
    pins, nxt = pinterest.search(query, row["bookmark"] if row else None)
    now = time.time()
    with db_lock, db() as c:
        c.execute("INSERT INTO queries(query,bookmark,exhausted,last_used) VALUES(?,?,?,?) "
                  "ON CONFLICT(query) DO UPDATE SET bookmark=excluded.bookmark, exhausted=excluded.exhausted, "
                  "last_used=excluded.last_used", (query, nxt, 0 if nxt else 1, now))
        for p in pins:
            c.execute("INSERT OR IGNORE INTO pins(sig,data,query,added) VALUES(?,?,?,?)",
                      (p["sig"], json.dumps(p, ensure_ascii=False), query, now))
    return pins


def unseen_count(c):
    return c.execute("SELECT COUNT(*) FROM pins WHERE shown=0 AND status=''").fetchone()[0]


def fill_pool(target, max_queries=None):
    """Garante pelo menos `target` candidatos não vistos, buscando mais no Pinterest."""
    with fetch_lock:
        with db_lock, db() as c:
            have = unseen_count(c)
            if have >= target:
                return
            queries = pick_queries(c, k=max_queries or (3 if have < target / 3 else 1))
        for q in queries:
            try:
                fetch_query(q)
            except Exception as e:
                print(f"[aviso] busca '{q}' falhou: {e}", file=sys.stderr)

# ----------------------------------------------------- aprendizado visual

emb_lock = threading.Lock()
wake = threading.Event()
_pool = ThreadPoolExecutor(4)


def embed_pending(limit=32, budget=None):
    """Calcula o vetor visual dos pins que ainda não têm. Prioridade: os que você marcou/salvou."""
    if not visual.ENABLED:
        return 0
    start, done = time.time(), 0
    with emb_lock:
        while done < limit and (budget is None or time.time() - start < budget):
            with db_lock, db() as c:
                rows = c.execute(
                    "SELECT sig, data, status, EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig) AS saved "
                    "FROM pins WHERE emb IS NULL AND (shown=0 OR status!='' OR "
                    "EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig)) "
                    "ORDER BY (status!='' OR saved) DESC, added DESC LIMIT 8").fetchall()
            if not rows:
                break

            def load(r):
                try:
                    f = local_image(r["sig"])
                    if f:
                        return visual.Image.open(f)
                    return visual.fetch_image(visual.small_url(json.loads(r["data"])["thumb"]))
                except Exception:
                    return None
            imgs = list(_pool.map(load, rows))
            ok = [(r, im) for r, im in zip(rows, imgs) if im is not None]
            vecs = []
            if ok:
                try:
                    vecs = visual.embed([im for _, im in ok])
                except Exception as e:
                    print(f"[aviso] falha no modelo visual: {e}", file=sys.stderr)
                    ok = []
            with db_lock, db() as c:
                for (r, _), v in zip(ok, vecs):
                    c.execute("UPDATE pins SET emb=? WHERE sig=?", (visual.to_blob(v), r["sig"]))
                good = {r["sig"] for r, _ in ok}
                for r in rows:
                    if r["sig"] not in good:
                        c.execute("UPDATE pins SET emb=x'' WHERE sig=?", (r["sig"],))
            done += len(rows)
    return done


def background_worker():
    """Em segundo plano: deixa o próximo lote de candidatos buscado e com vetor visual pronto."""
    while True:
        wake.wait(timeout=60)
        wake.clear()
        try:
            with db_lock, db() as c:
                has_taste = c.execute("SELECT 1 FROM pins WHERE status!='' LIMIT 1").fetchone() or \
                    c.execute("SELECT 1 FROM interests LIMIT 1").fetchone()
            if has_taste:
                for _ in range(3):              # deixa ~90 candidatos prontos (com vetor) pro próximo scroll
                    while embed_pending(limit=16):
                        pass
                    fill_pool(90, max_queries=1)
                while embed_pending(limit=16):
                    pass
        except Exception:
            traceback.print_exc()


def taste_vectors(c):
    pos, pos_w, neg = [], [], []
    for r in c.execute("SELECT emb, status, EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig) AS saved "
                       "FROM pins WHERE (status!='' OR EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig)) "
                       "AND emb IS NOT NULL AND length(emb)>0"):
        v = visual.from_blob(r["emb"])
        if r["status"] == "disliked":
            neg.append(v)
        elif r["saved"] or r["status"] == "liked":
            pos.append(v)
            pos_w.append(W_SAVE if r["saved"] else W_LIKE)
    np = visual.np
    return (np.array(pos, np.float32).reshape(-1, visual.DIM), np.array(pos_w, np.float32),
            np.array(neg, np.float32).reshape(-1, visual.DIM))


def rank01(values):
    order = sorted(range(len(values)), key=lambda i: values[i])
    r = [0.0] * len(values)
    for k, i in enumerate(order):
        r[i] = k / max(1, len(values) - 1)
    return r


def build_feed(n):
    fill_pool(n * 2)                     # normalmente o trabalhador já deixou isso pronto
    embed_pending(limit=40, budget=3)   # o resto fica pro trabalhador em segundo plano
    with db_lock, db() as c:
        weights = load_weights(c)
        rows = c.execute("SELECT sig, data, emb FROM pins WHERE shown=0 AND status='' "
                         "ORDER BY added DESC LIMIT 600").fetchall()
        cands, tag_s = [], []
        for r in rows:
            p = json.loads(r["data"])
            s = score(p, weights)
            if s < -1.0:          # tags parecidas demais com o que você marcou "mostrar menos"
                c.execute("UPDATE pins SET shown=1 WHERE sig=?", (r["sig"],))
                continue
            cands.append((p, r["emb"]))
            tag_s.append(s)
        final = [t + random.uniform(0, 0.6) for t in tag_s]
        use_visual = False
        if visual.ENABLED and cands:
            pos, pos_w, neg = taste_vectors(c)
            use_visual = len(pos) >= 2
        if use_visual:
            idx = [i for i, (_, e) in enumerate(cands) if e]
            vis_rank = [0.45] * len(cands)          # sem vetor ainda: fica no meio
            if idx:
                mat = visual.np.stack([visual.from_blob(cands[i][1]) for i in idx])
                vs, negmax = visual.visual_scores(mat, pos, pos_w, neg)
                rr = rank01(list(vs))
                for j, i in enumerate(idx):
                    vis_rank[i] = rr[j]
                    if negmax[j] > 0.9:             # quase igual a algo que você rejeitou
                        vis_rank[i] = -1
            tr = rank01(tag_s)
            # O visual pesa mais que as tags; um pouco de aleatoriedade pra variar o feed.
            final = [0.65 * vis_rank[i] + 0.35 * tr[i] + random.uniform(0, 0.12) for i in range(len(cands))]
        order = sorted(range(len(cands)), key=lambda i: -final[i])
        out = [cands[i][0] for i in order if final[i] > -0.3][:n]
        for p in out:
            c.execute("UPDATE pins SET shown=1 WHERE sig=?", (p["sig"],))
        res = decorate(c, out)
    wake.set()   # prepara o próximo lote enquanto você rola
    return res


def search_feed(query):
    with db_lock, db() as c:
        c.execute("DELETE FROM queries WHERE query=? AND exhausted=1", (query,))
    with fetch_lock:
        pins = fetch_query(query)
    with db_lock, db() as c:
        pins = [p for p in pins if (c.execute("SELECT status FROM pins WHERE sig=?", (p["sig"],))
                                     .fetchone() or {"status": ""})["status"] != "disliked"]
        for p in pins:
            c.execute("UPDATE pins SET shown=1 WHERE sig=?", (p["sig"],))
        return decorate(c, pins)


def decorate(c, pins):
    for p in pins:
        r = c.execute("SELECT status FROM pins WHERE sig=?", (p["sig"],)).fetchone()
        p["status"] = r["status"] if r else ""
        p["saved_in"] = [x[0] for x in c.execute("SELECT collection_id FROM saves WHERE sig=?", (p["sig"],))]
    return pins


def get_pin(c, sig):
    r = c.execute("SELECT data FROM pins WHERE sig=?", (sig,)).fetchone()
    return json.loads(r["data"]) if r else None


def set_status(sig, action):
    with db_lock, db() as c:
        pin = get_pin(c, sig)
        if not pin:
            raise KeyError("pin desconhecido")
        old = c.execute("SELECT status FROM pins WHERE sig=?", (sig,)).fetchone()["status"]
        new = {"like": "liked", "dislike": "disliked", "clear": ""}[action]
        if old == new:
            new = ""  # clicar de novo desfaz
        if old == "liked":
            bump(c, pin, -W_LIKE)
        if old == "disliked":
            bump(c, pin, -W_DISLIKE)
        if new == "liked":
            bump(c, pin, W_LIKE)
        if new == "disliked":
            bump(c, pin, W_DISLIKE)
        c.execute("UPDATE pins SET status=? WHERE sig=?", (new, sig))
    wake.set()
    return new

# ------------------------------------------------------------ coleções


def safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().strip(".")
    return name[:60] or "Sem nome"


def coll_path(name):
    return os.path.join(COLL_DIR, safe_name(name))


def list_collections():
    with db_lock, db() as c:
        out = []
        for r in c.execute("SELECT id, name FROM collections ORDER BY created DESC"):
            saves = c.execute("SELECT sig FROM saves WHERE collection_id=? ORDER BY saved_at DESC",
                              (r["id"],)).fetchall()
            out.append({"id": r["id"], "name": r["name"], "count": len(saves),
                        "covers": [s["sig"] for s in saves[:4]]})
        return out


def create_collection(name):
    name = safe_name(name)
    with db_lock, db() as c:
        if c.execute("SELECT 1 FROM collections WHERE name=?", (name,)).fetchone():
            raise ValueError("Já existe uma coleção com esse nome")
        cur = c.execute("INSERT INTO collections(name,created) VALUES(?,?)", (name, time.time()))
        os.makedirs(coll_path(name), exist_ok=True)
        return {"id": cur.lastrowid, "name": name}


def coll_name(c, cid):
    r = c.execute("SELECT name FROM collections WHERE id=?", (cid,)).fetchone()
    if not r:
        raise KeyError("coleção não existe")
    return r["name"]


def save_pin(sig, cid):
    with db_lock, db() as c:
        pin = get_pin(c, sig)
        name = coll_name(c, cid)
        if not pin:
            raise KeyError("pin desconhecido")
        if c.execute("SELECT 1 FROM saves WHERE sig=? AND collection_id=?", (sig, cid)).fetchone():
            return
        existing = c.execute("SELECT file FROM saves WHERE sig=? LIMIT 1", (sig,)).fetchone()
    folder = coll_path(name)
    os.makedirs(folder, exist_ok=True)
    ext = os.path.splitext(urlparse(pin["image"]).path)[1] or ".jpg"
    dest = os.path.join(folder, sig + ext)
    if existing and os.path.exists(existing["file"]):
        shutil.copyfile(existing["file"], dest)
    else:
        try:
            pinterest.download(pin["image"], dest)
        except Exception:
            pinterest.download(pin["thumb"], dest)
    with db_lock, db() as c:
        first_save = not c.execute("SELECT 1 FROM saves WHERE sig=?", (sig,)).fetchone()
        c.execute("INSERT INTO saves(sig,collection_id,file,saved_at) VALUES(?,?,?,?)",
                  (sig, cid, dest, time.time()))
        if first_save:
            bump(c, pin, W_SAVE)
        if c.execute("SELECT length(emb) FROM pins WHERE sig=?", (sig,)).fetchone()[0] == 0:
            c.execute("UPDATE pins SET emb=NULL WHERE sig=?", (sig,))  # tenta de novo com o arquivo local
    wake.set()


def unsave_pin(sig, cid):
    with db_lock, db() as c:
        r = c.execute("SELECT file FROM saves WHERE sig=? AND collection_id=?", (sig, cid)).fetchone()
        if not r:
            return
        c.execute("DELETE FROM saves WHERE sig=? AND collection_id=?", (sig, cid))
        if not c.execute("SELECT 1 FROM saves WHERE sig=?", (sig,)).fetchone():
            pin = get_pin(c, sig)
            if pin:
                bump(c, pin, -W_SAVE)
    if os.path.exists(r["file"]):
        os.remove(r["file"])


def collection_pins(cid):
    with db_lock, db() as c:
        name = coll_name(c, cid)
        pins = []
        for r in c.execute("SELECT sig FROM saves WHERE collection_id=? ORDER BY saved_at DESC", (cid,)):
            p = get_pin(c, r["sig"])
            if p:
                pins.append(p)
        return {"id": cid, "name": name, "pins": decorate(c, pins)}


def rename_collection(cid, new):
    new = safe_name(new)
    with db_lock, db() as c:
        old = coll_name(c, cid)
        if new == old:
            return
        if c.execute("SELECT 1 FROM collections WHERE name=?", (new,)).fetchone():
            raise ValueError("Já existe uma coleção com esse nome")
        if os.path.exists(coll_path(old)):
            os.rename(coll_path(old), coll_path(new))
        c.execute("UPDATE collections SET name=? WHERE id=?", (new, cid))
        for r in c.execute("SELECT sig, file FROM saves WHERE collection_id=?", (cid,)).fetchall():
            c.execute("UPDATE saves SET file=? WHERE sig=? AND collection_id=?",
                      (os.path.join(coll_path(new), os.path.basename(r["file"])), r["sig"], cid))


def delete_collection(cid):
    with db_lock, db() as c:
        sigs = [r["sig"] for r in c.execute("SELECT sig FROM saves WHERE collection_id=?", (cid,))]
    for s in sigs:
        unsave_pin(s, cid)
    with db_lock, db() as c:
        name = coll_name(c, cid)
        c.execute("DELETE FROM collections WHERE id=?", (cid,))
    shutil.rmtree(coll_path(name), ignore_errors=True)


def local_image(sig):
    with db_lock, db() as c:
        for r in c.execute("SELECT file FROM saves WHERE sig=?", (sig,)):
            if os.path.exists(r["file"]):
                return r["file"]
    return None

# ---------------------------------------------------------------- HTTP

MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def file(self, path):
        if not path or not os.path.isfile(path):
            return self.send(404, {"error": "não encontrado"})
        with open(path, "rb") as f:
            self.send(200, f.read(), MIME.get(os.path.splitext(path)[1].lower(), "application/octet-stream"))

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def route(self, method):
        u = urlparse(self.path)
        path, qs = u.path, {k: v[0] for k, v in parse_qs(u.query).items()}
        # Só aceita chamadas do próprio app (evita que outro site mexa no seu PinLocal).
        if method == "POST" and self.headers.get("X-PinLocal") != "1":
            return self.send(403, {"error": "origem não permitida"})
        try:
            if method == "GET":
                if path in ("/", "/colecoes", "/colecao"):
                    return self.file(os.path.join(STATIC, "index.html"))
                if path.startswith("/static/"):
                    p = os.path.normpath(os.path.join(STATIC, unquote(path[8:])))
                    return self.file(p if p.startswith(STATIC) else None)
                if path.startswith("/img/"):
                    return self.file(local_image(path[5:]))
                if path == "/api/feed":
                    q = qs.get("q", "").strip()
                    return self.send(200, search_feed(q) if q else build_feed(int(qs.get("n", 30))))
                if path == "/api/collections":
                    return self.send(200, list_collections())
                if path == "/api/collection":
                    return self.send(200, collection_pins(int(qs["id"])))
                if path == "/api/interests":
                    with db_lock, db() as c:
                        return self.send(200, [r["topic"] for r in c.execute(
                            "SELECT topic FROM interests ORDER BY added")])
                if path == "/api/lan":
                    u = lan_url()
                    return self.send(200, {"url": u, "qr": qr_svg(u) if u else None})
                if path == "/api/profile":
                    with db_lock, db() as c:
                        top = [{"term": r["term"][2:], "w": round(r["weight"], 2)} for r in c.execute(
                            "SELECT term, weight FROM terms WHERE weight>0 ORDER BY weight DESC LIMIT 20")]
                        low = [{"term": r["term"][2:], "w": round(r["weight"], 2)} for r in c.execute(
                            "SELECT term, weight FROM terms WHERE weight<0 ORDER BY weight LIMIT 12")]
                        emb = c.execute("SELECT COUNT(*) FROM pins WHERE length(emb)>0").fetchone()[0]
                        pos, _, neg = taste_vectors(c) if visual.ENABLED else ([], [], [])
                        vis = {"enabled": visual.ENABLED, "error": visual.ERROR, "embedded": emb,
                               "pos": len(pos), "neg": len(neg)}
                        return self.send(200, {"top": top, "low": low, "visual": vis})
            else:
                b = self.body()
                if path == "/api/action":
                    return self.send(200, {"status": set_status(b["sig"], b["action"])})
                if path == "/api/save":
                    cid = b.get("collection_id")
                    if not cid:
                        cid = create_collection(b["new_name"])["id"]
                    save_pin(b["sig"], int(cid))
                    return self.send(200, {"ok": True, "collection_id": cid})
                if path == "/api/unsave":
                    unsave_pin(b["sig"], int(b["collection_id"]))
                    return self.send(200, {"ok": True})
                if path == "/api/collections/create":
                    return self.send(200, create_collection(b["name"]))
                if path == "/api/collections/rename":
                    rename_collection(int(b["id"]), b["name"])
                    return self.send(200, {"ok": True})
                if path == "/api/collections/delete":
                    delete_collection(int(b["id"]))
                    return self.send(200, {"ok": True})
                if path == "/api/collections/open":
                    with db_lock, db() as c:
                        folder = coll_path(coll_name(c, int(b["id"])))
                    os.makedirs(folder, exist_ok=True)
                    os.startfile(folder) if os.name == "nt" else None
                    return self.send(200, {"ok": True})
                if path == "/api/interests/add":
                    t = b["topic"].strip().lower()[:80]
                    if t:
                        with db_lock, db() as c:
                            c.execute("INSERT OR IGNORE INTO interests VALUES(?,?)", (t, time.time()))
                    return self.send(200, {"ok": True})
                if path == "/api/interests/remove":
                    with db_lock, db() as c:
                        c.execute("DELETE FROM interests WHERE topic=?", (b["topic"],))
                    return self.send(200, {"ok": True})
            self.send(404, {"error": "rota desconhecida"})
        except (KeyError, ValueError) as e:
            self.send(400, {"error": str(e).strip("'")})
        except Exception as e:
            traceback.print_exc()
            self.send(500, {"error": f"{type(e).__name__}: {e}"})


LAN = "--lan" in sys.argv


def lan_ip():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.0.1", 9))   # não envia nada; só descobre qual placa de rede é a da LAN
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def lan_url():
    ip = lan_ip() if LAN else None
    return f"http://{ip}:{PORT}" if ip else None


def qr_svg(text):
    try:
        import io
        import qrcode
        import qrcode.image.svg
        b = io.BytesIO()
        qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=12, border=2).save(b)
        return b.getvalue().decode()
    except Exception:
        return None


def print_qr(text):
    try:
        import qrcode
        q = qrcode.QRCode(border=1)
        q.add_data(text)
        q.print_ascii(invert=True)
    except Exception:
        pass


def main():
    srv = ThreadingHTTPServer(("0.0.0.0" if LAN else "127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}"
    print(f"PinLocal rodando em {url}  (Ctrl+C pra parar)")
    if LAN:
        lu = lan_url()
        print()
        print("  No celular (mesmo Wi-Fi), abra:  " + (lu or "não achei o IP da rede"))
        if lu:
            print_qr(lu)
        print()
    print("Aprendizado visual: " + ("ligado" if visual.ENABLED else f"desligado ({visual.ERROR})"))
    threading.Thread(target=background_worker, daemon=True).start()
    wake.set()
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
