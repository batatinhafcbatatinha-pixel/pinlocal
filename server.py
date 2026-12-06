"""PinLocal: um feed do Pinterest com curtidas, coleções e salvamentos 100% locais.

Rodar:  python server.py   (abre http://127.0.0.1:8765)
Só usa a biblioteca padrão do Python, então não precisa instalar nada.
"""
import contextlib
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

import net
import pinterest
import visual

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("PINLOCAL_DATA") or os.path.join(ROOT, "data")
COLL_DIR = os.path.join(DATA, "colecoes")
POSTER_DIR = os.path.join(DATA, "capas")       # capa (imagem) dos vídeos salvos, pra grade e pro aprendizado visual
DB_PATH = os.path.join(DATA, "pinlocal.db")
STATIC = os.path.join(ROOT, "static")
PORT = int(os.environ.get("PINLOCAL_PORT") or 8765)

os.makedirs(COLL_DIR, exist_ok=True)
os.makedirs(POSTER_DIR, exist_ok=True)
VIDEO_EXT = (".mp4", ".webm", ".mov", ".m4v")
net.configure(os.path.join(DATA, "rede.json"))   # pausas pedidas pelo Pinterest valem mesmo após reiniciar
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
CREATE TABLE IF NOT EXISTS avoid (topic TEXT PRIMARY KEY, added REAL);   -- temas "mostrar menos"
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
    _cols = [r[1] for r in _c.execute("PRAGMA table_info(pins)")]
    if "emb" not in _cols:
        _c.execute("ALTER TABLE pins ADD COLUMN emb BLOB")   # vetor visual (CLIP); b'' = falhou
    if "phash" not in _cols:
        _c.execute("ALTER TABLE pins ADD COLUMN phash TEXT")  # hash perceptual (duplicatas); '' = falhou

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


# ------------------------------------------------- temas do seu gosto
# As tags que você curte viram "temas" (tags parecidas se juntam: "gym", "gym workout" => um tema).
# O feed reparte as vagas entre os temas: o que você mais curte ganha mais espaço, mas com teto,
# os outros temas também aparecem, e uma fatia fica pra exploração (coisas fora dos seus temas
# que mesmo assim combinam com seu gosto, pelo visual e pelas tags).

GENERIC = set("""outfit outfits photo photos photography picture pictures wallpaper wallpapers art girl girls boy boys
man men woman women aesthetics life summer winter spring autumn black white dark light vintage cute beautiful best
new old love day night background iphone instagram quotes""".split())
EXPLORE_SHARE = 0.2      # fatia do feed pra recomendações fora dos seus temas
TOP_CAP = 0.45           # nenhum tema passa disso do feed, por mais que você curta
SOFTEN = 0.6             # achata as diferenças de peso entre temas (1 = proporcional puro)
MAX_TOPICS = 8


def content_words(text):
    return {w for w in re.findall(r"[a-zà-ÿ]{3,}", (text or "").lower()) if w not in STOP and w not in GENERIC}


def taste_topics(c, weights=None):
    """Lista de temas [{label, phrases, words, weight}], do mais forte pro mais fraco."""
    weights = load_weights(c) if weights is None else weights
    avoids = avoid_list(c)
    cands, seen = [], set()
    for r in c.execute("SELECT topic FROM interests ORDER BY added"):
        t = r["topic"]
        cands.append((t, 3.0 + max(weights.get("p:" + t, 0), 0)))
        seen.add(t)
    for r in c.execute("SELECT term, weight FROM terms WHERE term LIKE 'p:%' AND weight > 0 "
                       "ORDER BY weight DESC LIMIT 80"):
        if r["term"][2:] not in seen and not label_avoided(r["term"][2:], avoids) and supported(c, r["term"]):
            cands.append((r["term"][2:], r["weight"]))
    cands.sort(key=lambda x: -x[1])
    topics = []
    for label, w in cands:
        ws = content_words(label)
        if not ws:
            continue
        t = next((t for t in topics if t["words"] & ws), None)
        if t:
            t["weight"] += w
            t["phrases"].append(label)
            if len(ws) <= 3:
                t["words"] |= ws
        elif len(topics) < MAX_TOPICS:
            topics.append({"label": label, "phrases": [label], "words": set(ws), "weight": w})
    topics.sort(key=lambda t: -t["weight"])
    return topics


# ------------------------------------------- tag só conta se se repetir
# O Pinterest às vezes põe tag sem sentido numa foto ("o diabo veste prada" numa foto da Scarlett).
# Uma tag só vira tema/busca automática se aparecer em MIN_SUPPORT pins diferentes que você curtiu
# ou salvou; tag de uma foto só fica valendo apenas na nota (que é 80% visual mesmo).
MIN_SUPPORT = 3
_support = {"t": 0, "n": -1, "p": {}, "w": {}}


def support(c):
    """{'p': {tag: nº de pins}, 'w': {palavra: nº de pins}} dos pins curtidos/salvos (cache de 60 s)."""
    n = c.execute("SELECT (SELECT COUNT(*) FROM pins WHERE status='liked') + (SELECT COUNT(*) FROM saves)").fetchone()[0]
    if n == _support["n"] and time.time() - _support["t"] < 60:
        return _support
    ps, ws = {}, {}
    for r in c.execute("SELECT data FROM pins WHERE status='liked' "
                       "OR EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig)"):
        phrases, words = features(json.loads(r["data"]))
        for p in phrases:
            ps[p] = ps.get(p, 0) + 1
        for w in words:
            ws[w] = ws.get(w, 0) + 1
    _support.update(t=time.time(), n=n, p=ps, w=ws)
    return _support


def supported(c, term):
    """term no formato da tabela terms ('p:tag' / 'w:palavra')."""
    sp = support(c)
    return sp["p" if term.startswith("p:") else "w"].get(term[2:], 0) >= MIN_SUPPORT


# ------------------------------------------------ temas "mostrar menos"
# Não somem do feed: o pin que bate com um deles só desce na ordem. Se ele também combina com um
# tema que você quer (ou com seu gosto visual), desce bem menos.
AVOID_ALONE = 0.35       # multiplica a nota do pin que só tem o tema indesejado
AVOID_MIXED = 0.75       # ... que tem o tema indesejado junto com um tema/visual que você quer
AVOID_VISUAL = 0.85      # a partir desse rank visual conta como "combina com seu gosto"


def avoid_list(c, ignore=frozenset()):
    """[(tema, palavras)] dos temas indesejados; `ignore` = palavras buscadas (busca explícita vence)."""
    out = []
    for r in c.execute("SELECT topic FROM avoid ORDER BY added"):
        t = r["topic"]
        ws = content_words(t) or set(re.findall(r"[a-zà-ÿ0-9]{2,}", t))
        if ws and not (ws & ignore):
            out.append((t, ws))
    return out


def hits_avoid(phrases, words, avoids):
    """Palavras dos temas indesejados que esse pin tem (vazio = não bate com nenhum)."""
    hit = set()
    for t, ws in avoids:
        if t in phrases or ws <= words:
            hit |= ws
    return hit


def label_avoided(label, avoids):
    lw = content_words(label) or set(re.findall(r"[a-zà-ÿ0-9]{2,}", label.lower()))
    return any(ws <= lw for _, ws in avoids)


def match_topic(words, topics, qwords=frozenset()):
    """Índice do tema que mais combina com essas palavras (None = fora dos seus temas)."""
    best, bs = None, 0
    for i, t in enumerate(topics):
        sc = len(t["words"] & words) + 2 * len(t["words"] & qwords)
        if sc > bs:
            best, bs = i, sc
    return best


def pin_topic(pin, topics, query=None):
    _, words = features(pin)
    return match_topic(words, topics, frozenset(content_words(query)))


def allot(topics, slots):
    """Reparte `slots` vagas entre os temas (método D'Hondt com pesos achatados e teto por tema)."""
    soft = [max(t["weight"], 0.01) ** SOFTEN for t in topics]
    cap = max(1, math.ceil(slots * TOP_CAP / (1 - EXPLORE_SHARE))) if len(topics) > 1 else slots
    got = [0] * len(topics)
    for _ in range(slots):
        opts = [i for i in range(len(topics)) if got[i] < cap]
        if not opts:
            break
        i = max(opts, key=lambda i: soft[i] / (got[i] + 1))
        got[i] += 1
    return got


def related_queries(c, topics, exhausted):
    """Buscas de exploração: tags que você curtiu um pouco mas que não são dos seus temas,
    ou misturas de duas palavras fortes."""
    tw = set().union(*(t["words"] for t in topics)) if topics else set()
    avoids = avoid_list(c)
    aw = set().union(*(ws for _, ws in avoids)) if avoids else set()
    out = [r["term"][2:] for r in c.execute(
        "SELECT term FROM terms WHERE term LIKE 'p:%' AND weight > 0 ORDER BY weight DESC LIMIT 80")
        if not (content_words(r["term"][2:]) & tw) and not label_avoided(r["term"][2:], avoids)
        and supported(c, r["term"])]
    top_words = [r["term"][2:] for r in c.execute(
        "SELECT term FROM terms WHERE term LIKE 'w:%' AND weight > 0 ORDER BY weight DESC LIMIT 30")
        if r["term"][2:] not in GENERIC and r["term"][2:] not in aw and supported(c, r["term"])][:12]
    if len(top_words) >= 2:
        out.append(" ".join(random.sample(top_words, 2)))
    return [q for q in out if q not in exhausted]


def pick_queries(c, k=2):
    """Escolhe as próximas buscas, equilibrando os temas: tema forte busca mais, mas tema que já tem
    muito candidato guardado espera a vez; sempre entra também uma busca de exploração de vez em quando."""
    topics = taste_topics(c)
    exhausted = {r["query"] for r in c.execute("SELECT query FROM queries WHERE exhausted=1")}
    pool = [0] * len(topics)
    for r in c.execute("SELECT query, COUNT(*) AS n FROM pins WHERE shown=0 AND status='' GROUP BY query"):
        i = match_topic(content_words(r["query"]), topics)
        if i is not None:
            pool[i] += r["n"]
    cands = {}
    for i, t in enumerate(topics):
        qs = [q for q in t["phrases"][:5] if q not in exhausted]
        if qs:
            cands[random.choice(qs)] = (t["weight"] ** SOFTEN) / (1 + pool[i] / 20)
    explore = related_queries(c, topics, exhausted)
    if explore:
        total = sum(cands.values()) or 1.0
        cands[random.choice(explore[:20])] = max(total * 0.3, 0.5)
    chosen = []
    while cands and len(chosen) < k:
        qs, ws = zip(*cands.items())
        q = random.choices(qs, weights=[max(w, 0.05) for w in ws])[0]
        chosen.append(q)
        del cands[q]
    return chosen

# --------------------------------------------- nada de repetido / já salvo

DUP_HAMMING = 6        # bits diferentes no hash perceptual (de 64) pra considerar a mesma imagem
DUP_COS = 0.955        # similaridade visual (CLIP) a partir da qual é a mesma foto/vídeo


class Dedup:
    """Reconhece pins que você já salvou, ou cópias deles (outra resolução, recompressão, repost),
    e também repetições dentro do mesmo lote."""

    def __init__(self, c=None):
        self.sigs, self.media, self.hashes, self.vecs = set(), set(), [], []
        for r in [] if c is None else c.execute("SELECT sig, data, phash, emb FROM pins p WHERE EXISTS(SELECT 1 FROM saves s WHERE s.sig=p.sig)"):
            self.add(r["sig"], json.loads(r["data"]), r["phash"], r["emb"])

    @staticmethod
    def _keys(pin):
        out = set()
        for u in (pin.get("video"), pin.get("image")):
            if u:
                out.add(os.path.basename(urlparse(u).path))   # mesmo arquivo em outra resolução
        return out

    def add(self, sig, pin, phash, emb):
        self.sigs.add(sig)
        self.media |= self._keys(pin)
        if phash:
            self.hashes.append(phash)
        if emb and visual.ENABLED:
            self.vecs.append(visual.from_blob(emb))

    def is_dup(self, sig, pin, phash, emb):
        if sig in self.sigs or (self._keys(pin) & self.media):
            return True
        if phash and any(visual.hamming(phash, h) <= DUP_HAMMING for h in self.hashes):
            return True
        if emb and self.vecs and visual.ENABLED:
            if float((visual.np.stack(self.vecs) @ visual.from_blob(emb)).max()) >= DUP_COS:
                return True
        return False

# ------------------------------------------------------------- ranking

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
            old = c.execute("SELECT data FROM pins WHERE sig=?", (p["sig"],)).fetchone()
            if old:
                prev = json.loads(old["data"])
                if prev.get("video") and not p.get("video"):
                    p["video"] = prev["video"]          # não perde um vídeo já resolvido
                c.execute("UPDATE pins SET data=? WHERE sig=?", (json.dumps(p, ensure_ascii=False), p["sig"]))
            else:
                c.execute("INSERT INTO pins(sig,data,query,added) VALUES(?,?,?,?)",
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
            if net.paused():
                break
            try:
                fetch_query(q)
            except net.Blocked as e:
                print(f"[aviso] Pinterest pediu pausa ({e.retry_in:.0f} s); sem buscas até lá", file=sys.stderr)
                break
            except Exception as e:
                print(f"[aviso] busca '{q}' falhou: {e}", file=sys.stderr)

# ----------------------------------------------------- aprendizado visual

emb_lock = threading.Lock()
wake = threading.Event()
_pool = ThreadPoolExecutor(4)


RETRY = object()   # falha passageira (pausa/timeout): tenta de novo depois, não marca como quebrada


def _load_image(r, bg=False):
    try:
        f = local_image(r["sig"])
        if f:
            return visual.Image.open(f)
        with net.background() if bg else contextlib.nullcontext():
            return visual.fetch_image(visual.small_url(json.loads(r["data"])["thumb"]))
    except (net.Blocked, TimeoutError):
        return RETRY
    except Exception:
        return None


def _process(rows):
    """Calcula hash perceptual (+ vetor visual, se o modelo estiver instalado) das linhas dadas."""
    bg = net.is_bg()      # as threads do pool não herdam a prioridade; passa adiante
    imgs = list(_pool.map(lambda r: _load_image(r, bg), rows))
    later = {r["sig"] for r, im in zip(rows, imgs) if im is RETRY}
    ok = [(r, im) for r, im in zip(rows, imgs) if im is not None and im is not RETRY]
    hashes = {}
    for r, im in ok:
        try:
            hashes[r["sig"]] = visual.dhash(im)
        except Exception:
            pass
    vecs = {}
    need = [(r, im) for r, im in ok if visual.ENABLED and r["emb"] is None]
    if need:
        try:
            for (r, _), v in zip(need, visual.embed([im for _, im in need])):
                vecs[r["sig"]] = v
        except Exception as e:
            print(f"[aviso] falha no modelo visual: {e}", file=sys.stderr)
    with db_lock, db() as c:
        for r in rows:
            if r["sig"] in later:
                continue
            if r["phash"] is None:
                c.execute("UPDATE pins SET phash=? WHERE sig=?", (hashes.get(r["sig"], ""), r["sig"]))
            if visual.ENABLED and r["emb"] is None:
                v = vecs.get(r["sig"])
                c.execute("UPDATE pins SET emb=? WHERE sig=?", (visual.to_blob(v) if v is not None else b"", r["sig"]))
    return len(rows) - len(later)


def _missing():
    return "(phash IS NULL OR emb IS NULL)" if visual.ENABLED else "phash IS NULL"


def embed_pending(limit=32, budget=None):
    """Calcula hash/vetor visual dos pins que ainda não têm. Prioridade: os que você marcou/salvou."""
    if not visual.HAVE_PIL:
        return 0
    start, done = time.time(), 0
    with emb_lock:
        while done < limit and (budget is None or time.time() - start < budget):
            with db_lock, db() as c:
                rows = c.execute(
                    "SELECT sig, data, status, emb, phash, EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig) AS saved "
                    f"FROM pins WHERE {_missing()} AND (shown=0 OR status!='' OR "
                    "EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig)) "
                    "ORDER BY (status!='' OR saved) DESC, added DESC LIMIT 8").fetchall()
            if not rows:
                break
            if not _process(rows):
                break            # tudo ficou pra depois (Pinterest em pausa/lento): não fica em loop
            done += len(rows)
    return done


def embed_sigs(sigs, budget=6.0):
    """Hash/vetor de pins específicos (resultados de busca), com limite de tempo."""
    if not visual.HAVE_PIL or not sigs:
        return
    start = time.time()
    sigs = list(sigs)
    with emb_lock:
        for i in range(0, len(sigs), 16):
            if time.time() - start > budget:
                break
            chunk = sigs[i:i + 16]
            with db_lock, db() as c:
                rows = c.execute(f"SELECT sig, data, emb, phash FROM pins WHERE {_missing()} AND sig IN "
                                 f"({','.join('?' * len(chunk))})", chunk).fetchall()
            if rows:
                _process(rows)


def background_worker():
    """Em segundo plano: deixa o próximo lote de candidatos buscado e com vetor visual pronto."""
    while True:
        wake.wait(timeout=60)
        wake.clear()
        if net.paused():
            continue      # Pinterest pediu pausa: o fundo não insiste
        try:
            with db_lock, db() as c:
                has_taste = c.execute("SELECT 1 FROM pins WHERE status!='' LIMIT 1").fetchone() or \
                    c.execute("SELECT 1 FROM interests LIMIT 1").fetchone()
            if has_taste:
                with net.background():          # cede a vez pro que você está pedindo agora
                    for _ in range(3):          # deixa ~90 candidatos prontos (com vetor) pro próximo scroll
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


W_VISUAL = 0.8      # peso da imagem na nota (o resto é das tags)
VIS_RESCUE = 0.75   # a partir desse rank visual, tags negativas não escondem o pin


def rank01(values):
    order = sorted(range(len(values)), key=lambda i: values[i])
    r = [0.0] * len(values)
    for k, i in enumerate(order):
        r[i] = k / max(1, len(values) - 1)
    return r


def taste_scores(c, cands, weights, jitter=0.12, ignore=frozenset()):
    """cands: lista de (pin, emb). Nota de 'quanto combina com você' (tags + visual), já com um pouco de
    aleatoriedade. Valores < -0.3 = parecido demais com algo que você rejeitou.
    `ignore`: palavras buscadas, que não contam como tema indesejado."""
    vis_rank = None
    final = _taste_scores(c, cands, weights, jitter)
    if isinstance(final, tuple):
        final, vis_rank = final
    avoids = avoid_list(c, ignore)
    if not avoids:
        return final
    topics = taste_topics(c, weights)
    for i, (p, _) in enumerate(cands):
        if final[i] <= -1:
            continue
        phrases, words = features(p)
        hit = hits_avoid(phrases, words, avoids)
        if not hit:
            continue
        wanted = match_topic(words - hit, topics) is not None or (vis_rank and vis_rank[i] >= AVOID_VISUAL)
        if final[i] > 0:
            final[i] *= AVOID_MIXED if wanted else AVOID_ALONE
        else:   # nota zero/negativa: desce um pouco, mas sem cair no corte de -0.3 (não some)
            final[i] = max(final[i] - (0.05 if wanted else 0.2), min(final[i], -0.29))
    return final


def _taste_scores(c, cands, weights, jitter):
    tag_s = [score(p, weights) for p, _ in cands]
    pos = neg = None
    if visual.ENABLED and cands:
        pos, pos_w, neg = taste_vectors(c)
    if pos is None or len(pos) < 2:
        return [-1 if t < -1.0 else t + random.uniform(0, 0.6 * jitter / 0.12) for t in tag_s]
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
    # O visual pesa bem mais que as tags (o Pinterest erra muita tag); um pouco de aleatoriedade pra variar.
    # Tags muito negativas só cortam o pin se a imagem também não parecer com o que você curte.
    return ([-1 if tag_s[i] < -1.0 and vis_rank[i] < VIS_RESCUE
             else W_VISUAL * vis_rank[i] + (1 - W_VISUAL) * tr[i] + random.uniform(0, jitter)
             for i in range(len(cands))], vis_rank)


def interleave(groups):
    """Mistura listas já ordenadas espalhando cada uma pelo feed (nada de blocos de um tema só)."""
    keyed = []
    for g in groups:
        for k, item in enumerate(g):
            keyed.append(((k + random.uniform(0.1, 0.9)) / len(g), item))
    keyed.sort(key=lambda x: x[0])
    return [item for _, item in keyed]


def build_feed(n):
    fill_pool(n * 2)                     # normalmente o trabalhador já deixou isso pronto
    embed_pending(limit=40, budget=3)   # o resto fica pro trabalhador em segundo plano
    with db_lock, db() as c:
        weights = load_weights(c)
        topics = taste_topics(c, weights)
        dedup = Dedup(c)
        rows = c.execute("SELECT sig, data, emb, phash, query FROM pins WHERE shown=0 AND status='' "
                         "ORDER BY added DESC LIMIT 600").fetchall()
        cands, meta = [], []
        for r in rows:
            p = json.loads(r["data"])
            if dedup.is_dup(r["sig"], p, r["phash"], r["emb"]):
                c.execute("UPDATE pins SET shown=1 WHERE sig=?", (r["sig"],))   # já salvo (ou cópia): nunca mostra
                continue
            cands.append((p, r["emb"]))
            meta.append(r)
        final = taste_scores(c, cands, weights)
        for i, f in enumerate(final):
            if f <= -1:                    # tags/visual parecidos demais com o que você marcou "mostrar menos"
                c.execute("UPDATE pins SET shown=1 WHERE sig=?", (cands[i][0]["sig"],))
        order = [i for i in sorted(range(len(cands)), key=lambda i: -final[i]) if final[i] > -0.3]

        # Reparte as vagas: temas (proporcional ao gosto, com teto) + exploração.
        picked, used = [], set()
        batch = Dedup()                    # sem repetição dentro do mesmo lote

        def take(i):
            r = meta[i]
            if i in used or batch.is_dup(r["sig"], cands[i][0], r["phash"], r["emb"]):
                return False
            used.add(i)
            batch.add(r["sig"], cands[i][0], r["phash"], r["emb"])
            return True

        if topics:
            groups_idx = {}
            for i in order:
                groups_idx.setdefault(pin_topic(cands[i][0], topics, meta[i]["query"]), []).append(i)
            explore_n = max(1, round(n * EXPLORE_SHARE))
            quota = allot(topics, n - explore_n)
            groups = []
            for key, q in list(enumerate(quota)) + [(None, explore_n)]:
                g = []
                for i in groups_idx.get(key, []):
                    if len(g) >= q:
                        break
                    if take(i):
                        g.append(i)
                if g:
                    groups.append(g)
            # Faltou candidato em algum tema: completa com os melhores que sobraram.
            extra = []
            for i in order:
                if sum(map(len, groups)) + len(extra) >= n:
                    break
                if take(i):
                    extra.append(i)
            if extra:
                groups.append(extra)
            picked = interleave(groups)
        else:
            for i in order:
                if len(picked) >= n:
                    break
                if take(i):
                    picked.append(i)
        out = [cands[i][0] for i in picked]
        for p in out:
            c.execute("UPDATE pins SET shown=1 WHERE sig=?", (p["sig"],))
        res = decorate(c, out)
    wake.set()   # prepara o próximo lote enquanto você rola
    return res


def _rows_for(c, pins):
    out = {}
    for p in pins:
        r = c.execute("SELECT status, emb, phash FROM pins WHERE sig=?", (p["sig"],)).fetchone()
        out[p["sig"]] = r
    return out


def search_feed(query, page=0):
    """Busca seguindo seu gosto. Na 1ª página: primeiro o termo buscado combinado com seus temas mais
    fortes (ex.: 'michael jackson' + 'academia'/'praia'), ordenado pelo seu gosto; depois os resultados
    normais da busca. Nas páginas seguintes: os resultados normais, levemente reordenados pelo gosto."""
    qwords = content_words(query) or set(re.findall(r"[a-zà-ÿ0-9]{2,}", query.lower()))
    combos = []
    with db_lock, db() as c:
        if page == 0:
            c.execute("DELETE FROM queries WHERE query=? AND exhausted=1", (query,))
            topics = [t for t in taste_topics(c) if not (t["words"] & qwords)][:3]
            combos = [(f"{query} {t['label']}", t["weight"] ** SOFTEN) for t in topics]
            for cq, _ in combos:
                c.execute("DELETE FROM queries WHERE query=? AND exhausted=1", (cq,))
    personal, pweight = [], {}
    with fetch_lock:
        for cq, w in combos:
            try:
                got = fetch_query(cq)
            except net.Blocked:
                break                       # sem insistir: vai direto pra busca normal
            except Exception as e:
                print(f"[aviso] busca '{cq}' falhou: {e}", file=sys.stderr)
                continue
            for p in got:
                pweight.setdefault(p["sig"], (cq, w))
            personal += got
        base = fetch_query(query)
    # O resultado combinado tem que ser mesmo sobre o que você buscou; senão vai pro bloco normal.
    def about(p):
        _, words = features(p)
        return not qwords or bool(qwords & words)
    rest = [p for p in personal if not about(p)]
    personal = [p for p in personal if about(p)]
    base = base + rest
    embed_sigs([p["sig"] for p in personal + base])
    with db_lock, db() as c:
        weights = load_weights(c)
        dedup = Dedup(c)
        info = _rows_for(c, personal + base)

        def clean(pins):
            out = []
            for p in pins:
                r = info.get(p["sig"])
                if r and r["status"] == "disliked":
                    continue
                if dedup.is_dup(p["sig"], p, r and r["phash"], r and r["emb"]):
                    continue
                dedup.add(p["sig"], p, r and r["phash"], r and r["emb"])   # também tira repetidos entre si
                out.append(p)
            return out

        personal, base = clean(personal), clean(base)
        if personal:
            sc = taste_scores(c, [(p, info[p["sig"]]["emb"]) for p in personal], weights, jitter=0.05, ignore=qwords)
            # Cada tema em ordem de gosto; os temas se intercalam, o mais forte aparecendo mais vezes no topo.
            groups = {}
            for i in sorted(range(len(personal)), key=lambda i: -sc[i]):
                if sc[i] > -0.3:
                    groups.setdefault(pweight[personal[i]["sig"]], []).append(personal[i])
            keyed = [((k + random.uniform(0.1, 0.9)) / w, p)
                     for (_, w), g in groups.items() for k, p in enumerate(g)]
            personal = [p for _, p in sorted(keyed, key=lambda x: x[0])]
        if base:
            # Mantém a relevância da busca (posição original) e usa o gosto como desempate.
            sc = taste_scores(c, [(p, info[p["sig"]]["emb"]) for p in base], weights, jitter=0.05, ignore=qwords)
            pr = [1 - i / max(1, len(base) - 1) for i in range(len(base))]
            key = [0.6 * pr[i] + 0.4 * max(sc[i], 0) if sc[i] > -0.3 else -9 for i in range(len(base))]
            base = [base[i] for i in sorted(range(len(base)), key=lambda i: -key[i]) if key[i] > -9]
        pins = personal + base
        for p in pins:
            c.execute("UPDATE pins SET shown=1 WHERE sig=?", (p["sig"],))
        return decorate(c, pins)


def decorate(c, pins):
    for p in pins:
        r = c.execute("SELECT status FROM pins WHERE sig=?", (p["sig"],)).fetchone()
        p["status"] = r["status"] if r else ""
        files = c.execute("SELECT collection_id, file FROM saves WHERE sig=?", (p["sig"],)).fetchall()
        p["saved_in"] = [x["collection_id"] for x in files]
        p["local_video"] = any(x["file"].lower().endswith(VIDEO_EXT) for x in files)
    return pins


def resolve_video(sig):
    """URL do MP4 do pin; se a busca não trouxe, pega do pin completo e guarda."""
    with db_lock, db() as c:
        pin = get_pin(c, sig)
    if not pin:
        raise KeyError("pin desconhecido")
    if pin.get("video") or not pin.get("is_video"):
        return pin.get("video")
    try:
        url = pinterest.pin_video(pin.get("id"))
    except Exception as e:
        print(f"[aviso] não achei o vídeo do pin {sig}: {e}", file=sys.stderr)
        return None
    if url:
        pin["video"] = url
        with db_lock, db() as c:
            c.execute("UPDATE pins SET data=? WHERE sig=?", (json.dumps(pin, ensure_ascii=False), sig))
    return url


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
    if existing and os.path.exists(existing["file"]):
        dest = os.path.join(folder, os.path.basename(existing["file"]))
        shutil.copyfile(existing["file"], dest)
    else:
        dest = None
        vurl = resolve_video(sig) if pin.get("is_video") or pin.get("video") else None
        if vurl:
            try:
                dest = os.path.join(folder, sig + (os.path.splitext(urlparse(vurl).path)[1] or ".mp4"))
                pinterest.download(vurl, dest)
                poster = os.path.join(POSTER_DIR, sig + ".jpg")
                if not os.path.exists(poster):
                    try:
                        pinterest.download(pin["image"], poster)
                    except Exception:
                        pinterest.download(pin["thumb"], poster)
            except Exception as e:
                print(f"[aviso] vídeo não baixou, salvando a imagem: {e}", file=sys.stderr)
                dest = None
        if not dest:
            ext = os.path.splitext(urlparse(pin["image"]).path)[1] or ".jpg"
            dest = os.path.join(folder, sig + ext)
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
        c.execute("UPDATE pins SET phash=NULL WHERE sig=? AND phash=''", (sig,))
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
    with db_lock, db() as c:
        still = c.execute("SELECT 1 FROM saves WHERE sig=?", (sig,)).fetchone()
    poster = os.path.join(POSTER_DIR, sig + ".jpg")
    if not still and os.path.exists(poster):
        os.remove(poster)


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


def local_media(sig):
    """Arquivo salvo do pin (imagem ou vídeo)."""
    with db_lock, db() as c:
        for r in c.execute("SELECT file FROM saves WHERE sig=?", (sig,)):
            if os.path.exists(r["file"]):
                return r["file"]
    return None


def local_image(sig):
    """Imagem salva do pin; pra vídeo, a capa."""
    f = local_media(sig)
    if f and f.lower().endswith(VIDEO_EXT):
        poster = os.path.join(POSTER_DIR, sig + ".jpg")
        return poster if os.path.exists(poster) else None
    return f

# ---------------------------------------------------------------- HTTP

MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
        ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime"}


class ClientGone(Exception):
    """O navegador fechou a conexão antes de receber a resposta (recarregou, trocou de app...)."""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def handle(self):
        try:
            super().handle()
        except (ClientGone, ConnectionError):
            self.close_connection = True   # não é erro nosso; ignora em silêncio

    def _flush(self, body=b""):
        try:
            self.end_headers()
            if body:
                self.wfile.write(body)
        except ConnectionError as e:
            raise ClientGone() from e

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._flush(body)

    def file(self, path):
        if not path or not os.path.isfile(path):
            return self.send(404, {"error": "não encontrado"})
        ctype = MIME.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
        size = os.path.getsize(path)
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
        if not m or not (m.group(1) or m.group(2)):
            with open(path, "rb") as f:
                return self.send(200, f.read(), ctype)
        # Range: o navegador pede pedaços pra tocar/avançar vídeos
        if m.group(1):
            a = int(m.group(1))
            b = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:
            a, b = max(0, size - int(m.group(2))), size - 1
        if a >= size or a > b:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self._flush()
            return
        with open(path, "rb") as f:
            f.seek(a)
            body = f.read(b - a + 1)
        self.send_response(206)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self._flush(body)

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
                if path.startswith("/media/"):
                    return self.file(local_media(path[7:]))
                if path == "/api/video":
                    return self.send(200, {"url": resolve_video(qs["sig"])})
                if path == "/api/feed":
                    q = qs.get("q", "").strip()
                    if q:
                        return self.send(200, search_feed(q, int(qs.get("page", 0))))
                    return self.send(200, build_feed(int(qs.get("n", 30))))
                if path == "/api/collections":
                    return self.send(200, list_collections())
                if path == "/api/collection":
                    return self.send(200, collection_pins(int(qs["id"])))
                if path == "/api/interests":
                    with db_lock, db() as c:
                        return self.send(200, [r["topic"] for r in c.execute(
                            "SELECT topic FROM interests ORDER BY added")])
                if path == "/api/avoid":
                    with db_lock, db() as c:
                        return self.send(200, [r["topic"] for r in c.execute(
                            "SELECT topic FROM avoid ORDER BY added")])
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
                        return self.send(200, {"top": top, "low": low, "visual": vis, "rede": net.status()})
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
                if path == "/api/avoid/add":
                    t = b["topic"].strip().lower()[:80]
                    if t:
                        with db_lock, db() as c:
                            c.execute("INSERT OR IGNORE INTO avoid VALUES(?,?)", (t, time.time()))
                    return self.send(200, {"ok": True})
                if path == "/api/avoid/remove":
                    with db_lock, db() as c:
                        c.execute("DELETE FROM avoid WHERE topic=?", (b["topic"],))
                    return self.send(200, {"ok": True})
            self.send(404, {"error": "rota desconhecida"})
        except net.Blocked as e:
            mins = max(1, round(e.retry_in / 60))
            self.send(503, {"error": f"{e} (cerca de {mins} min)" if e.retry_in > 20 else str(e),
                            "retry_in": round(e.retry_in)})
        except TimeoutError as e:
            self.send(504, {"error": f"O Pinterest demorou pra responder; tente de novo. ({e})"})
        except (KeyError, ValueError) as e:
            self.send(400, {"error": str(e).strip("'")})
        except ClientGone:
            raise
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
