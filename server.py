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
import reddit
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
reddit.configure(DATA)                            # sessão do Reddit mandada pela extensão do Chrome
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
CREATE TABLE IF NOT EXISTS muted (term TEXT PRIMARY KEY);                 -- tags aprendidas que você apagou
CREATE TABLE IF NOT EXISTS collections (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, created REAL);
CREATE TABLE IF NOT EXISTS saves (
  sig TEXT, collection_id INTEGER, file TEXT, saved_at REAL, PRIMARY KEY (sig, collection_id)
);
CREATE TABLE IF NOT EXISTS focus (sig TEXT, term TEXT, at REAL, PRIMARY KEY (sig, term));  -- "o que te chamou atenção"
CREATE TABLE IF NOT EXISTS probes (sig TEXT, term TEXT, created REAL, done INTEGER DEFAULT 0,
  PRIMARY KEY (sig, term));                                     -- testes: qual parte do pin você curtiu?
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
    if "status_at" not in _cols:
        _c.execute("ALTER TABLE pins ADD COLUMN status_at REAL")  # quando curtiu/rejeitou (antigos: usa 'added')
    if "ai" not in _cols:
        _c.execute("ALTER TABLE pins ADD COLUMN ai INTEGER DEFAULT 0")  # 1 = você marcou "É IA"; 2 = filtro escondeu
    for _col, _typ in (("opens", "INTEGER DEFAULT 0"),   # quantas vezes abriu o pin
                       ("dwell", "REAL DEFAULT 0"),        # segundos olhando o pin aberto (somados)
                       ("opened_at", "REAL"),
                       ("seen_at", "REAL"),                # quando apareceu na tela (de verdade) pela 1ª vez
                       ("slot", "TEXT")):                  # por que entrou no feed: 't:tema', 'x', 'p:sig|tag'...
        if _col not in _cols:
            _c.execute(f"ALTER TABLE pins ADD COLUMN {_col} {_typ}")
    _c.execute("CREATE INDEX IF NOT EXISTS pins_status ON pins(status, status_at)")
    _c.execute("CREATE INDEX IF NOT EXISTS pins_slot ON pins(slot, seen_at)")
    _c.execute("CREATE INDEX IF NOT EXISTS pins_ai ON pins(ai)")
    _c.execute("CREATE INDEX IF NOT EXISTS saves_time ON saves(saved_at)")

# ---------------------------------------------------------- "algoritmo"
# Cada pin vem com "visual_annotation" (tags que o próprio Pinterest gera pra imagem).
# Curtir/salvar soma peso às tags e palavras do pin; "mostrar menos" subtrai. O que você fez há
# mais tempo vale menos (o gosto muda), e tags que você apagou no "Meu gosto" não contam.
# O feed busca no Pinterest usando as tags de maior peso + seus temas,
# e ordena os candidatos pela soma dos pesos das tags deles.

STOP = set("""a an and the of for with in on to by from at or is are this that your you my our
de da do das dos e o os as um uma para com em no na nos nas por que ideas idea inspiration
design style aesthetic""".split())
W_LIKE, W_SAVE, W_DISLIKE = 1.0, 1.4, -1.5
W_OPEN, W_OPEN_LONG = 0.3, 0.5   # abriu e ficou olhando 3+ s / 12+ s (sinal fraco; só se não curtiu/salvou)
OPEN_MIN, OPEN_LONG = 3.0, 12.0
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


HALF_LIFE_DAYS = 90     # curtida/salvo de 90 dias atrás vale metade...
MIN_DECAY = 0.2         # ... mas nunca menos que 20%
_wcache = {"key": None, "t": 0.0, "w": {}}


def decay(ts, now=None):
    if not ts:
        return 1.0
    age = max(0.0, ((now or time.time()) - ts) / 86400)
    return max(MIN_DECAY, 0.5 ** (age / HALF_LIFE_DAYS))


def muted_terms(c):
    return {r["term"] for r in c.execute("SELECT term FROM muted")}


_tkey = {"t": 0.0, "k": None}


def taste_changed():
    _tkey["t"] = 0.0


def _taste_key(c):
    """Muda sempre que você curte, rejeita, salva, remove ou apaga uma tag (cache de 2 s;
    quem muda algo chama taste_changed())."""
    if time.time() - _tkey["t"] < 2:
        return _tkey["k"]
    _tkey.update(t=time.time(), k=_taste_key_now(c))
    return _tkey["k"]


def _taste_key_now(c):
    return tuple(c.execute(
        "SELECT (SELECT COUNT(*) FROM pins WHERE status!=''), (SELECT MAX(status_at) FROM pins), "
        "(SELECT COUNT(*) FROM saves), (SELECT MAX(saved_at) FROM saves), "
        "(SELECT COUNT(*) FROM muted), (SELECT group_concat(term) FROM muted), "
        "(SELECT COUNT(*) FROM pins WHERE ai=1), (SELECT MAX(opened_at) FROM pins), "
        "(SELECT COUNT(*) FROM focus), (SELECT MAX(at) FROM focus), "
        "(SELECT COUNT(*) FROM pins WHERE slot LIKE 'p:%' AND seen_at IS NOT NULL)").fetchone())


def taste_rows(c):
    """Pins que você curtiu/salvou/rejeitou (ou abriu e ficou olhando), com o peso de cada um já com
    o decaimento."""
    now, out = time.time(), []
    for r in c.execute("SELECT sig, data, emb, status, ai, dwell, opened_at, COALESCE(status_at, added) AS st, "
                       "(SELECT MIN(saved_at) FROM saves s WHERE s.sig=pins.sig) AS sv FROM pins "
                       "WHERE status!='' OR dwell>=? OR EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig)",
                       (OPEN_MIN,)):
        pos = 0.0 if r["ai"] == 1 else (W_LIKE * decay(r["st"], now) if r["status"] == "liked" else 0.0) \
            + (W_SAVE * decay(r["sv"], now) if r["sv"] else 0.0)
        if not pos and r["status"] == "" and r["ai"] != 1 and (r["dwell"] or 0) >= OPEN_MIN:
            pos = (W_OPEN_LONG if r["dwell"] >= OPEN_LONG else W_OPEN) * decay(r["opened_at"], now)
        neg = W_DISLIKE * decay(r["st"], now) if r["status"] == "disliked" else 0.0
        out.append((r, pos, neg))
    return out


# ------------------------------------------- o que te chamou atenção?
# Uma foto pode ser salva por motivos bem diferentes (a pessoa, a roupa, o lugar, o visual).
# Você pode dizer qual foi (opcional): as tags escolhidas pesam mais e as outras quase nada.
# Sem resposta, o feed testa (ver "testes" mais abaixo) e aprende pelo que você faz depois.
VISUAL_FOCUS = "__visual__"   # "o visual em geral"
FOCUS_IN, FOCUS_OUT = 1.8, 0.3
FOCUS_VIS_OUT = 0.4           # escolheu só tags: a imagem dele pesa menos no gosto visual
FOCUS_MAX_OPTS = 10


def focus_options(pin, c=None):
    """Tags do pin que dá pra escolher como 'o que chamou atenção'."""
    muted = muted_terms(c) if c is not None else set()
    out, seen = [], set()
    for a in pin.get("annotations") or []:
        a = a.strip().lower()
        if a.startswith("r/") or a in muted or a in seen or not content_words(a):
            continue
        seen.add(a)
        out.append(a)
    return out[:FOCUS_MAX_OPTS]


def focus_map(c):
    """{sig: set(termos escolhidos)}"""
    out = {}
    for r in c.execute("SELECT sig, term FROM focus"):
        out.setdefault(r["sig"], set()).add(r["term"])
    return out


def term_mults(c):
    """{sig: (mult_por_tag: dict, mult_padrão, mult_visual)} a partir das escolhas e dos testes."""
    out = {}
    for sig, terms in focus_map(c).items():
        tags = terms - {VISUAL_FOCUS}
        out[sig] = ({t: FOCUS_IN for t in tags}, FOCUS_OUT, 1.0 if VISUAL_FOCUS in terms or not tags else FOCUS_VIS_OUT)
    for sig, res in probe_results(c).items():
        if sig in out:
            continue          # o que você disse vale mais que o teste
        m = {t: max(PROBE_MIN_MULT, min(PROBE_MAX_MULT, 1 + PROBE_HIT * h - PROBE_MISS * miss))
             for t, (h, miss) in res.items() if h or miss}
        if m:
            out[sig] = (m, 1.0, 1.0)
    return out


def load_weights(c):
    """Peso de cada tag ('p:...') e palavra ('w:...'), recalculado das suas curtidas, salvos e
    rejeições (as recentes valem mais), sem as tags apagadas. Cache até algo mudar."""
    key = _taste_key(c)
    if key == _wcache["key"]:
        return dict(_wcache["w"])
    muted, w, mults = muted_terms(c), {}, term_mults(c)
    for r, pos, neg in taste_rows(c):
        delta = pos + neg
        if not delta:
            continue
        phrases, words = features(json.loads(r["data"]))
        tm, default, _ = mults.get(r["sig"], ({}, 1.0, 1.0))
        wm = {}
        for t, m in tm.items():          # palavra de uma tag escolhida/testada herda o peso da tag
            for x in content_words(t):
                wm[x] = max(wm.get(x, 0.0), m)
        for p in phrases - muted:
            w["p:" + p] = w.get("p:" + p, 0.0) + delta * tm.get(p, default)
        for x in words - muted:
            w["w:" + x] = w.get("w:" + x, 0.0) + delta * WORD_FACTOR * wm.get(x, default)
    _wcache.update(key=key, t=time.time(), w=w)
    return dict(w)


def top_terms(weights, prefix="p:", positive=True, limit=80):
    items = [(k[2:], v) for k, v in weights.items() if k.startswith(prefix) and (v > 0 if positive else v < 0)]
    return sorted(items, key=lambda x: -x[1] if positive else x[1])[:limit]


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
EXPLORE_SHARE = 0.3      # fatia do feed pra recomendações fora dos seus temas
TOP_CAP = 0.3            # nenhum tema passa disso do feed, por mais que você curta
SOFTEN = 0.4             # achata as diferenças de peso entre temas (1 = proporcional puro)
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
    for term, wt in top_terms(weights):
        if term not in seen and not label_avoided(term, avoids) and supported(c, "p:" + term):
            cands.append((term, wt))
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
_support = {"n": None, "p": {}, "w": {}}


def support(c):
    """{'p': {tag: nº de pins}, 'w': {palavra: nº de pins}} dos pins curtidos/salvos."""
    n = _taste_key(c)
    if n == _support["n"]:
        return _support
    ps, ws = {}, {}
    for r in c.execute("SELECT data FROM pins WHERE status='liked' "
                       "OR EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig)"):
        phrases, words = features(json.loads(r["data"]))
        for p in phrases:
            ps[p] = ps.get(p, 0) + 1
        for w in words:
            ws[w] = ws.get(w, 0) + 1
    _support.update(n=n, p=ps, w=ws)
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
    weights = load_weights(c)
    out = [t for t, _ in top_terms(weights)
           if not (content_words(t) & tw) and not label_avoided(t, avoids) and supported(c, "p:" + t)]
    top_words = [t for t, _ in top_terms(weights, "w:", limit=30)
                 if t not in GENERIC and t not in aw and supported(c, "w:" + t)][:12]
    if len(top_words) >= 2:
        out.append(" ".join(random.sample(top_words, 2)))
    return [q for q in out if q not in exhausted]


# ---------------------------------------- buscas guiadas pela imagem
# O Pinterest não deixa visitante anônimo pedir "pins parecidos com esta foto" (os ids vêm
# criptografados e o endpoint dá 404). Então isso é feito aqui: as fotos que você curtiu/salvou são
# agrupadas pelo vetor visual (k-means), e cada grupo de fotos parecidas vira buscas pelas tags que
# as fotos DELE têm em comum. Tag errada de uma foto só não entra; quem decide o que buscar é a imagem.
VIS_CLUSTERS = 8
VIS_QUERY_SHARE = 0.7    # peso dos grupos visuais na escolha das buscas, relativo aos temas por tag
_vcache = {"key": None, "t": 0.0, "v": []}


def visual_topics(c):
    """[{phrases, weight, size}] dos grupos visuais, do mais forte pro mais fraco."""
    if not visual.ENABLED:
        return []
    key = _taste_key(c)
    if key == _vcache["key"]:
        return _vcache["v"]
    np = visual.np
    rows = [(r, pos) for r, pos, _ in taste_rows(c) if pos > 0 and r["emb"]]
    out = []
    if len(rows) >= 2 * MIN_SUPPORT:
        X = np.stack([visual.from_blob(r["emb"]) for r, _ in rows])
        wts = np.array([pos for _, pos in rows], np.float32)
        k = max(1, min(VIS_CLUSTERS, len(rows) // 15))
        C = X[np.random.default_rng(0).choice(len(X), k, replace=False)].copy()
        for _ in range(15):                       # k-means esférico (similaridade de cosseno)
            lab = (X @ C.T).argmax(1)
            for j in range(k):
                m = lab == j
                if m.any():
                    v = X[m].mean(0)
                    C[j] = v / (np.linalg.norm(v) or 1)
        lab = (X @ C.T).argmax(1)
        sp, avoids, muted = support(c)["p"], avoid_list(c), muted_terms(c)
        feats = [features(json.loads(r["data"]))[0] for r, _ in rows]
        for j in range(k):
            idx = np.where(lab == j)[0]
            if len(idx) < MIN_SUPPORT:
                continue
            cnt = {}
            for i in idx:
                for p in feats[i]:
                    cnt[p] = cnt.get(p, 0) + 1
            # tags comuns no grupo e típicas DELE (não as que aparecem em tudo que você salva)
            ranked = sorted(((n * n / sp.get(p, n), p) for p, n in cnt.items()
                             if n >= MIN_SUPPORT and p not in muted and content_words(p)
                             and not label_avoided(p, avoids)), reverse=True)
            if ranked:
                out.append({"phrases": [p for _, p in ranked[:4]], "weight": float(wts[idx].sum()),
                            "size": int(len(idx))})
    out.sort(key=lambda t: -t["weight"])
    _vcache.update(key=key, t=time.time(), v=out)
    return out


REDDIT_SHARE = 0.2       # fração das buscas automáticas (pelas suas tags) que vão pro Reddit, se conectado
REDDIT_COL_SHARE = 0.15  # peso extra, no sorteio das buscas, do nome das coleções no Reddit
REDDIT_SUB_SHARE = 0.25  # e dos subreddits de onde vieram os posts que você curtiu/salvou
REDDIT_MAX_SHARE = 0.35  # no máx. isso de cada lote do feed vem do Reddit
REDDIT_MAX_PER_SUB = 5   # e no máx. isso de um mesmo subreddit por lote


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
    vt = visual_topics(c)
    if vt:
        total = sum(cands.values()) or 1.0
        vw = sum(t["weight"] for t in vt) or 1.0
        for t in vt:
            qs = [q for q in t["phrases"] if q not in exhausted and q not in cands]
            if qs:
                cands[random.choice(qs)] = total * VIS_QUERY_SHARE * t["weight"] / vw
    explore = related_queries(c, topics, exhausted)
    if explore:
        total = sum(cands.values()) or 1.0
        cands[random.choice(explore[:20])] = max(total * 0.3, 0.5)
    reddit_on = reddit.connected()
    if reddit_on:
        # Nome das suas coleções também vira busca no Reddit (quase sempre é o nome de alguém, que tem sub).
        cols = c.execute("SELECT c.name, COUNT(s.sig) AS n FROM collections c JOIN saves s "
                         "ON s.collection_id=c.id GROUP BY c.id").fetchall()
        tn = sum(r["n"] for r in cols) or 1
        total = sum(cands.values()) or 1.0
        for r in cols:
            rq = reddit.TAG_PREFIX + r["name"].strip().lower()
            if rq not in exhausted:
                cands[rq] = cands.get(rq, 0) + total * REDDIT_COL_SHARE * r["n"] / tn
        # Subreddits dos posts do Reddit que você curtiu/salvou: o sinal mais direto que existe.
        subs = {}
        for r in c.execute("SELECT data FROM pins WHERE sig LIKE 'rd!_%' ESCAPE '!' AND (status='liked' "
                           "OR EXISTS(SELECT 1 FROM saves s WHERE s.sig=pins.sig))"):
            sub = next((a for a in json.loads(r["data"]).get("annotations") or [] if a.startswith("r/")), None)
            if sub:
                subs[sub] = subs.get(sub, 0) + 1
        sn = sum(subs.values()) or 1
        for sub, n in subs.items():
            if sub not in exhausted:
                cands[sub] = cands.get(sub, 0) + total * REDDIT_SUB_SHARE * n / sn
    chosen = []
    while cands and len(chosen) < k:
        qs, ws = zip(*cands.items())
        q = random.choices(qs, weights=[max(w, 0.05) for w in ws])[0]
        del cands[q]
        # Parte das buscas pelas suas tags vai pro Reddit (subreddits dessa tag), no mesmo ranking.
        rq = reddit.TAG_PREFIX + q
        if reddit_on and not reddit.is_query(q) and rq not in exhausted and random.random() < REDDIT_SHARE:
            q = rq
        chosen.append(q)
    return chosen

# ------------------------------------------------------------- testes
# Você salvou/curtiu um pin com várias tags (ex.: "kim kardashian", "bikini", "praia") e não disse o
# que chamou atenção. Nos próximos lotes entram alguns pins buscados por CADA uma dessas tags sozinha;
# o que você faz com eles (curte, salva, abre e olha, ou passa reto / rejeita) diz qual tag era a que
# importava, e o peso das tags daquele pin se ajusta.
PROBE_TERMS = 4          # tags testadas por pin
PROBE_SOURCES = 4        # pins sendo testados ao mesmo tempo
PROBE_SHARE = 0.1        # fatia de cada lote pros testes
PROBE_DAYS = 10          # teste sem conclusão nesse prazo para
PROBE_HIT, PROBE_MISS = 0.5, 0.15            # cada acerto/erro mexe isso no peso da tag
PROBE_MIN_MULT, PROBE_MAX_MULT = 0.5, 2.0
PROBE_DONE_MISSES = 4    # tag que passou reto isso tudo já está respondida
ENGAGED = f"(p.status='liked' OR p.dwell>={OPEN_MIN} OR EXISTS(SELECT 1 FROM saves s WHERE s.sig=p.sig))"


def start_probes(c, sig):
    if c.execute("SELECT 1 FROM focus WHERE sig=? UNION SELECT 1 FROM probes WHERE sig=?", (sig, sig)).fetchone():
        return
    pin = get_pin(c, sig)
    if not pin:
        return
    avoids, terms, used = avoid_list(c), [], set()
    for t in focus_options(pin, c):
        ws = content_words(t)
        if ws & used or label_avoided(t, avoids):
            continue
        used |= ws
        terms.append(t)
    if len(terms) < 2:
        return                # uma tag só: não tem o que descobrir
    now = time.time()
    c.executemany("INSERT OR IGNORE INTO probes(sig, term, created) VALUES(?,?,?)",
                  [(sig, t, now) for t in terms[:PROBE_TERMS]])
    for r in c.execute("SELECT sig FROM probes WHERE done=0 GROUP BY sig ORDER BY MAX(created) DESC").fetchall()[PROBE_SOURCES:]:
        c.execute("UPDATE probes SET done=1 WHERE sig=?", (r["sig"],))


def probe_results(c):
    """{sig: {tag: (acertos, erros)}} de todos os testes (os já encerrados continuam valendo)."""
    out = {}
    for r in c.execute(f"SELECT pr.sig, pr.term, "
                       f"COALESCE(SUM(CASE WHEN {ENGAGED} THEN 1 ELSE 0 END), 0) AS hits, "
                       f"COALESCE(SUM(CASE WHEN NOT {ENGAGED} AND p.seen_at IS NOT NULL "
                       f"THEN (CASE WHEN p.status='disliked' THEN 2 ELSE 1 END) ELSE 0 END), 0) AS miss "
                       f"FROM probes pr LEFT JOIN pins p ON p.slot = 'p:' || pr.sig || '|' || pr.term "
                       f"GROUP BY pr.sig, pr.term"):
        out.setdefault(r["sig"], {})[r["term"]] = (r["hits"], r["miss"])
    return out


def active_probes(c):
    """[(sig, tag)] ainda sem resposta. Encerra os vencidos, os respondidos e os que você explicou."""
    now = time.time()
    c.execute("UPDATE probes SET done=1 WHERE done=0 AND (created < ? OR sig IN (SELECT sig FROM focus))",
              (now - PROBE_DAYS * 86400,))
    res = probe_results(c)
    out = []
    for r in c.execute("SELECT sig, term FROM probes WHERE done=0").fetchall():
        h, m = res.get(r["sig"], {}).get(r["term"], (0, 0))
        if not h and m < PROBE_DONE_MISSES:
            out.append((r["sig"], r["term"]))
    for sig in {r["sig"] for r in c.execute("SELECT sig FROM probes WHERE done=0")} - {s for s, _ in out}:
        c.execute("UPDATE probes SET done=1 WHERE sig=?", (sig,))
    return out


def probe_queries(c):
    """Tags em teste que estão sem candidatos guardados: precisam de busca."""
    exhausted = {r["query"] for r in c.execute("SELECT query FROM queries WHERE exhausted=1")}
    out = []
    for _, t in active_probes(c):
        if t in exhausted or t in out:
            continue
        n = c.execute("SELECT COUNT(*) FROM pins WHERE query=? AND shown=0 AND status=''", (t,)).fetchone()[0]
        if n < 2:
            out.append(t)
    return out


# --------------------------------------- o que você faz com cada tipo de vaga
# Cada pin do feed guarda por que entrou (tema X, exploração, teste). Tema cujos pins você vê e passa
# reto ganha menos vagas; tema que você abre/curte/salva mais que a média, mais vagas.
RATE_DAYS = 30
RATE_PRIOR = 20          # até ter dados, fica perto da média
RATE_MIN_SEEN = 60       # abaixo disso (no total) nem ajusta
RATE_MIN, RATE_MAX = 0.6, 1.5


def slot_rates(c):
    """{slot: fator} (1 = na média de interação)."""
    rows = c.execute(f"SELECT slot, COUNT(*) AS n, SUM(CASE WHEN {ENGAGED} THEN 1 ELSE 0 END) AS e "
                     f"FROM pins p WHERE seen_at > ? AND slot IS NOT NULL GROUP BY slot",
                     (time.time() - RATE_DAYS * 86400,)).fetchall()
    tn, te = sum(r["n"] for r in rows), sum(r["e"] or 0 for r in rows)
    if tn < RATE_MIN_SEEN:
        return {}
    g = (te + 1) / (tn + 2)
    return {r["slot"]: max(RATE_MIN, min(RATE_MAX, ((r["e"] or 0) + RATE_PRIOR * g) / (r["n"] + RATE_PRIOR) / g))
            for r in rows}


# ------------------------------------------------- filtro de conteúdo de IA
# O Pinterest só filtra IA pra conta logada (e não manda nenhuma marcação de IA pro visitante anônimo).
# 1) Texto: só termos inequívocos ("midjourney", "ai-generated", "gerada com IA", #aiart...). Esconde.
# 2) Visual: aprende SÓ com o que você marca "É IA" (os pins achados pelo texto não servem de exemplo:
#    testando, o detector aprendia o assunto deles, batom e academia, e não o "jeito" de IA).
#    Esconde o que é quase igual a algo marcado e mais parecido com isso do que com seus favoritos.
AI_TEXT = re.compile(
    r"(midjourney|stable ?diffusion|\bai[- ]generated\b|\bgenerated (by|with|using) (an )?ai\b|\bmade (with|by|using) ai\b"
    r"|#ai(art|artwork|generated|girl|model|influencer|photo|photography|beauty|woman|women|creator)\b|#midjourney"
    r"|#stablediffusion|\bgerad[oa]s? (por|com) (ia|ai|intelig[eê]ncia artificial)\b"
    r"|\b(feit|criad)[oa]s? (por|com) (ia|ai|intelig[eê]ncia artificial)\b"
    r"|\b(arte|imagem|foto|modelo|influencer|garota|mulher) (de|com|por|feita com|gerada por) (ia|ai)\b"
    r"|\bai (art|artwork|influencer|model|girl)\b|\b(arte|garota|mulher|modelo|influencer) (ia|ai)\b|\bnano banana\b)", re.I)
AI_MIN_MARKS = 5       # o visual só entra depois de 5 pins marcados "É IA"
AI_SIM = 0.88          # quase igual a um pin marcado...
AI_MARGIN = 0.03       # ... e mais parecido com ele do que com seus favoritos
_aicache = {"key": None, "A": None, "P": None, "n": 0}


def ai_text(pin):
    m = AI_TEXT.search(" | ".join([pin.get("title", ""), pin.get("alt", ""), (pin.get("description") or "")[:500]]
                                  + list(pin.get("annotations") or [])))
    return m.group(0) if m else None


def ai_model(c):
    key = _taste_key(c)
    if key != _aicache["key"]:
        np = visual.np if visual.ENABLED else None
        A = [r["emb"] for r in c.execute("SELECT emb FROM pins WHERE ai=1 AND length(emb)>0")] if np else []
        P = [r["emb"] for r, pw, _ in taste_rows(c) if pw > 0 and r["emb"]] if np else []
        _aicache.update(key=key, n=len(A),
                        A=np.stack([visual.from_blob(e) for e in A]) if len(A) >= AI_MIN_MARKS else None,
                        P=np.stack([visual.from_blob(e) for e in P]) if P else None)
    return _aicache


def ai_check(c, items):
    """items: [(pin, emb)] -> lista de motivo (None = ok, 'texto: ...' ou 'visual') e detalhes do visual."""
    m = ai_model(c)
    out, info = [], []
    for p, emb in items:
        t = ai_text(p)
        d = None
        if m["A"] is not None and emb:
            v = visual.from_blob(emb)
            a = float((m["A"] @ v).max())
            r = float(visual.np.sort(m["P"] @ v)[-3:].mean()) if m["P"] is not None else 0.0
            d = {"ai_sim": round(a, 2), "real_sim": round(r, 2)}
        out.append(f"texto: “{t}”" if t else "visual" if d and d["ai_sim"] >= AI_SIM and
                   d["ai_sim"] - d["real_sim"] >= AI_MARGIN else None)
        info.append(d)
    return out, info


def ai_drop(c, pins, info):
    """Tira os pins de IA da lista (info: sig -> linha com emb/ai) e marca como escondidos."""
    flags, _ = ai_check(c, [(p, info[p["sig"]]["emb"] if info.get(p["sig"]) else None) for p in pins])
    keep = []
    for p, f in zip(pins, flags):
        r = info.get(p["sig"])
        if f or (r and r["ai"] == 1):
            c.execute("UPDATE pins SET ai=CASE WHEN ai=1 THEN 1 ELSE 2 END, shown=1 WHERE sig=?", (p["sig"],))
        else:
            keep.append(p)
    return keep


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
                pu = urlparse(u)
                if pu.hostname == "v.redd.it":   # todo vídeo do Reddit se chama CMAF_720.mp4: o id é a pasta
                    out.add("v.redd.it" + os.path.dirname(pu.path))
                else:
                    out.add(os.path.basename(pu.path))   # mesmo arquivo em outra resolução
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
    source = reddit if reddit.is_query(query) else pinterest    # "r/nome" busca no Reddit
    pins, nxt = source.search(query, row["bookmark"] if row else None)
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


def _usable_unseen(c, target):
    """Candidatos não vistos que o feed consegue usar. Pin do Reddit só conta até o teto dele no lote;
    senão uma fila cheia de Reddit (que o feed não pode usar toda) pararia as buscas no Pinterest."""
    rd = c.execute("SELECT COUNT(*) FROM pins WHERE shown=0 AND status='' AND sig LIKE 'rd!_%' ESCAPE '!'"
                   ).fetchone()[0]
    return unseen_count(c) - rd + min(rd, int(target * REDDIT_MAX_SHARE))


FILL_MAX_QUERIES = 4


def fill_pool(target, max_queries=None):
    """Garante pelo menos `target` candidatos não vistos: busca (Pinterest e Reddit) até chegar lá,
    no máximo `max_queries` buscas por vez."""
    with fetch_lock:
        with db_lock, db() as c:
            probes = probe_queries(c)[:2]      # testes precisam dos pins deles mesmo com a fila cheia
        for q in probes:
            _fetch_safe(q)
        with db_lock, db() as c:
            if _usable_unseen(c, target) >= target:
                return
            queries = pick_queries(c, k=max_queries or FILL_MAX_QUERIES)
        for q in queries:
            _fetch_safe(q)
            with db_lock, db() as c:
                if _usable_unseen(c, target) >= target:
                    return


def _fetch_safe(q):
    on_reddit = reddit.is_query(q)
    if not on_reddit and net.paused():
        return
    try:
        fetch_query(q)
    except net.Blocked as e:
        site = "Reddit" if on_reddit else "Pinterest"
        print(f"[aviso] {site} pediu pausa ({e.retry_in:.0f} s); sem buscas lá até então", file=sys.stderr)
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
    mults = term_mults(c)
    for r, pw, nw in taste_rows(c):
        pw *= mults.get(r["sig"], (None, None, 1.0))[2]
        if not r["emb"]:
            continue
        v = visual.from_blob(r["emb"])
        if nw and not pw:
            neg.append(v)
        elif pw:
            pos.append(v)
            pos_w.append(pw)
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


def taste_scores(c, cands, weights, jitter=0.2, ignore=frozenset()):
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


def build_feed(n, retry=True, rd_used=None):
    """rd_used: [total, {sub: n}] já usados no lote (a 2ª tentativa herda os tetos da 1ª)."""
    fill_pool(n * 2)                     # normalmente o trabalhador já deixou isso pronto
    embed_pending(limit=40, budget=3)   # o resto fica pro trabalhador em segundo plano
    with db_lock, db() as c:
        weights = load_weights(c)
        topics = taste_topics(c, weights)
        dedup = Dedup(c)
        rows = c.execute("SELECT sig, data, emb, phash, query FROM pins WHERE shown=0 AND status='' AND ai=0 "
                         "ORDER BY added DESC LIMIT 600").fetchall()
        cands, meta = [], []
        for r in rows:
            p = json.loads(r["data"])
            if dedup.is_dup(r["sig"], p, r["phash"], r["emb"]):
                c.execute("UPDATE pins SET shown=1 WHERE sig=?", (r["sig"],))   # já salvo (ou cópia): nunca mostra
                continue
            cands.append((p, r["emb"]))
            meta.append(r)
        flags, _ = ai_check(c, cands)
        if any(flags):                     # conteúdo de IA: some do feed
            for f, (p, _) in zip(flags, cands):
                if f:
                    c.execute("UPDATE pins SET ai=2, shown=1 WHERE sig=?", (p["sig"],))
            cands = [x for f, x in zip(flags, cands) if not f]
            meta = [x for f, x in zip(flags, meta) if not f]
        final = taste_scores(c, cands, weights)
        for i, f in enumerate(final):
            # Parecido demais com algo que você rejeitou: sai da fila. Se ficasse, contaria como "não visto"
            # e o fill_pool acharia que tem candidatos de sobra, até a fila ser só disso e o feed vir vazio.
            if f <= -0.3:
                c.execute("UPDATE pins SET shown=1 WHERE sig=?", (cands[i][0]["sig"],))
        order = [i for i in sorted(range(len(cands)), key=lambda i: -final[i]) if final[i] > -0.3]

        # Reparte as vagas: testes + temas (proporcional ao gosto e ao quanto você interage, com teto) + exploração.
        picked, used, slots = [], set(), {}
        batch = Dedup()                    # sem repetição dentro do mesmo lote

        rd_total, rd_sub = (rd_used[0], rd_used[1]) if rd_used else ([0], {})
        cap_n = n + (rd_used[2] if rd_used else 0)       # teto sobre o tamanho do lote inteiro

        def take(i):
            r = meta[i]
            if i in used or batch.is_dup(r["sig"], cands[i][0], r["phash"], r["emb"]):
                return False
            sub = r["sig"].startswith("rd_") and next(
                (a for a in cands[i][0].get("annotations") or [] if a.startswith("r/")), "r/?")
            # Reddit com teto por lote: não vira um feed de um subreddit só.
            if sub and (rd_total[0] >= cap_n * REDDIT_MAX_SHARE or rd_sub.get(sub, 0) >= REDDIT_MAX_PER_SUB):
                return False
            used.add(i)
            batch.add(r["sig"], cands[i][0], r["phash"], r["emb"])
            if sub:
                rd_total[0] += 1
                rd_sub[sub] = rd_sub.get(sub, 0) + 1
            return True

        # Testes: um pin por tag em teste (o melhor que veio da busca dela).
        probes = active_probes(c)
        random.shuffle(probes)
        probe_n = min(len(probes), max(1, round(n * PROBE_SHARE))) if probes else 0
        by_query, probe_pick = {}, []
        for i in order:
            by_query.setdefault(meta[i]["query"], []).append(i)
        for sig, term in probes:
            if len(probe_pick) >= probe_n:
                break
            for i in by_query.get(term, []):
                if cands[i][0]["sig"] != sig and take(i):
                    probe_pick.append(i)
                    slots[i] = f"p:{sig}|{term}"
                    break
        rest = n - len(probe_pick)

        if topics:
            rates = slot_rates(c)
            groups_idx = {}
            for i in order:
                groups_idx.setdefault(pin_topic(cands[i][0], topics, meta[i]["query"]), []).append(i)
            explore_n = max(1, round(rest * max(0.15, min(0.4, EXPLORE_SHARE * rates.get("x", 1.0)))))
            quota = allot([dict(t, weight=t["weight"] * rates.get("t:" + t["label"], 1.0)) for t in topics],
                          rest - explore_n)
            groups = [probe_pick] if probe_pick else []
            for key, q in list(enumerate(quota)) + [(None, explore_n)]:
                g = []
                for i in groups_idx.get(key, []):
                    if len(g) >= q:
                        break
                    if take(i):
                        g.append(i)
                        slots[i] = "x" if key is None else "t:" + topics[key]["label"]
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
            picked = list(probe_pick)
            for i in order:
                if len(picked) >= n:
                    break
                if take(i):
                    picked.append(i)
            picked = interleave([picked[:len(probe_pick)], picked[len(probe_pick):]]) if probe_pick else picked
        out = [cands[i][0] for i in picked]
        for i in picked:
            c.execute("UPDATE pins SET shown=1, slot=? WHERE sig=?", (slots.get(i, "e"), cands[i][0]["sig"]))
        res = decorate(c, out)
    if retry and len(res) < n // 2:   # a fila era quase só descarte (ou Reddit além do teto): busca mais e tenta de novo
        res += build_feed(n - len(res), retry=False, rd_used=(rd_total, rd_sub, len(res)))
    wake.set()   # prepara o próximo lote enquanto você rola
    return res


def sim_label(s):
    return "muito parecida" if s >= 0.85 else "parecida" if s >= 0.7 else "um pouco parecida"


def explain(sig):
    """Por que esse pin apareceu: foto sua mais parecida, tema, busca de origem e as tags que pesaram."""
    with db_lock, db() as c:
        pin = get_pin(c, sig)
        if not pin:
            raise KeyError("pin desconhecido")
        row = c.execute("SELECT query, emb, slot FROM pins WHERE sig=?", (sig,)).fetchone()
        weights = load_weights(c)
        topics = taste_topics(c, weights)
        phrases, words = features(pin)
        tags = {}
        for t, w in [(p, weights.get("p:" + p, 0.0)) for p in phrases] + \
                    [(x, weights.get("w:" + x, 0.0)) for x in words]:
            if abs(w) > abs(tags.get(t, 0.0)):
                tags[t] = w
        up = sorted(((t, w) for t, w in tags.items() if w > 0.05), key=lambda x: -x[1])[:6]
        down = sorted(((t, w) for t, w in tags.items() if w < -0.05), key=lambda x: x[1])[:6]
        ti = pin_topic(pin, topics, row["query"])
        avoided = [t for t, ws in avoid_list(c) if t in phrases or ws <= words]
        aif, aid = ai_check(c, [(pin, row["emb"])])
        m = ai_model(c)
        ai = {"flag": aif[0], "marks": m["n"], "need": AI_MIN_MARKS, "threshold": AI_SIM, "margin": AI_MARGIN,
              **(aid[0] or {})}
        similar = None
        if visual.ENABLED and row["emb"]:
            cand = [(r, pw) for r, pw, _ in taste_rows(c) if pw > 0 and r["emb"] and r["sig"] != sig]
            if cand:
                sims = visual.np.stack([visual.from_blob(r["emb"]) for r, _ in cand]) @ visual.from_blob(row["emb"])
                i = int(sims.argmax())
                r = cand[i][0]
                saved = c.execute("SELECT 1 FROM saves WHERE sig=?", (r["sig"],)).fetchone()
                d = json.loads(r["data"])
                s = float(sims[i])
                similar = {"sig": r["sig"], "sim": round(s, 2), "label": sim_label(s),
                           "src": f"/img/{r['sig']}" if saved else d.get("thumb"),
                           "title": d.get("title", ""), "saved": bool(saved),
                           "how": "salvou" if saved else "curtiu" if r["status"] == "liked" else "abriu e ficou olhando"}
        probe = None
        slot = row["slot"] or ""
        if slot.startswith("p:") and "|" in slot:
            psig, term = slot[2:].split("|", 1)
            src = get_pin(c, psig) or {}
            saved = c.execute("SELECT 1 FROM saves WHERE sig=?", (psig,)).fetchone()
            probe = {"term": term, "title": src.get("title") or src.get("alt") or "",
                     "src": f"/img/{psig}" if saved else src.get("thumb"), "saved": bool(saved)}
        rate = slot_rates(c).get(slot)
        return {"query": row["query"], "topic": topics[ti]["label"] if ti is not None else None,
                "similar": similar, "avoided": avoided, "ai": ai, "probe": probe,
                "rate": round(rate, 2) if rate else None,
                "up": [{"term": t, "w": round(w, 2)} for t, w in up],
                "down": [{"term": t, "w": round(w, 2)} for t, w in down]}


COL_QUERIES = 2   # buscas por página no feed "mais disso" de uma coleção


def collection_feed(cid, page=0):
    """Feed 'mais disso': busca pelas tags que as fotos da coleção têm em comum e ordena pela
    semelhança visual com elas (80%) e pelas tags (20%)."""
    with db_lock, db() as c:
        name = coll_name(c, cid)
        rows = c.execute("SELECT p.data, p.emb FROM saves s JOIN pins p ON p.sig=s.sig "
                         "WHERE s.collection_id=?", (cid,)).fetchall()
        muted, avoids = muted_terms(c), avoid_list(c)
    if not rows:
        return []
    cnt = {}
    for r in rows:
        for p in features(json.loads(r["data"]))[0]:
            cnt[p] = cnt.get(p, 0) + 1
    need = 2 if len(rows) >= 4 else 1
    qs = [p for p, n in sorted(cnt.items(), key=lambda x: -x[1])
          if n >= need and p not in muted and content_words(p) and not label_avoided(p, avoids)][:12] or [name]
    rq = reddit.TAG_PREFIX + name.strip().lower() if name and reddit.connected() else None
    if page == 0:
        with db_lock, db() as c:
            c.executemany("DELETE FROM queries WHERE query=? AND exhausted=1", [(q,) for q in qs + ([rq] if rq else [])])
    got, tried = [], 0
    with fetch_lock:
        for k in range(len(qs)):
            if tried >= COL_QUERIES:
                break
            q = qs[(page * COL_QUERIES + k) % len(qs)]
            try:
                res = fetch_query(q)
            except net.Blocked:
                break
            except Exception as e:
                print(f"[aviso] busca '{q}' falhou: {e}", file=sys.stderr)
                continue
            if res:
                tried += 1
                got += res
        if rq:      # + posts dos subreddits com o nome da coleção (no máx. o tanto que veio do Pinterest)
            try:
                got += fetch_query(rq)[:max(20, len(got))]
            except Exception as e:
                print(f"[aviso] Reddit '{rq}' falhou: {e}", file=sys.stderr)
    embed_sigs([p["sig"] for p in got])
    qset = set(qs)
    with db_lock, db() as c:
        dedup, info = Dedup(c), _rows_for(c, got)
        out = []
        for p in got:
            r = info.get(p["sig"])
            if (r and r["status"] == "disliked") or dedup.is_dup(p["sig"], p, r and r["phash"], r and r["emb"]):
                continue
            dedup.add(p["sig"], p, r and r["phash"], r and r["emb"])
            out.append(p)
        out = ai_drop(c, out, info)
        if not out:
            return []
        tag_s = [len(features(p)[0] & qset) for p in out]
        vis = [0.0] * len(out)
        cvecs = [visual.from_blob(r["emb"]) for r in rows if r["emb"]]
        if visual.ENABLED and cvecs:
            M = visual.np.stack(cvecs)
            for i, p in enumerate(out):
                e = info[p["sig"]]["emb"]
                if e:
                    s = M @ visual.from_blob(e)
                    vis[i] = float(visual.np.sort(s)[-min(3, len(s)):].mean())
                else:
                    vis[i] = None
        known = [v for v in vis if v is not None]
        mid = sorted(known)[len(known) // 2] if known else 0.0
        vr, tr = rank01([mid if v is None else v for v in vis]), rank01(tag_s)
        key = [W_VISUAL * vr[i] + (1 - W_VISUAL) * tr[i] + random.uniform(0, 0.05) for i in range(len(out))]
        out = [out[i] for i in sorted(range(len(out)), key=lambda i: -key[i])]
        return decorate(c, out)


def _rows_for(c, pins):
    out = {}
    for p in pins:
        r = c.execute("SELECT status, emb, phash, ai FROM pins WHERE sig=?", (p["sig"],)).fetchone()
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
            topics = [] if reddit.is_query(query) else \
                [t for t in taste_topics(c) if not (t["words"] & qwords)][:3]   # "r/x tema" não existe no Reddit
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

        personal, base = ai_drop(c, clean(personal), info), ai_drop(c, clean(base), info)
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
        r = c.execute("SELECT status, ai FROM pins WHERE sig=?", (p["sig"],)).fetchone()
        p["status"] = r["status"] if r else ""
        p["ai"] = (r["ai"] or 0) == 1 if r else False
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
        c.execute("UPDATE pins SET status=?, status_at=? WHERE sig=?", (new, time.time(), sig))
        if new == "liked":
            start_probes(c, sig)
    taste_changed()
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
        # Onde você salvou algo por último vem primeiro (coleção vazia: pela data de criação).
        for r in c.execute("SELECT id, name FROM collections ORDER BY "
                           "COALESCE((SELECT MAX(saved_at) FROM saves s WHERE s.collection_id=collections.id), created) DESC"):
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
        c.execute("INSERT INTO saves(sig,collection_id,file,saved_at) VALUES(?,?,?,?)",
                  (sig, cid, dest, time.time()))
        if c.execute("SELECT length(emb) FROM pins WHERE sig=?", (sig,)).fetchone()[0] == 0:
            c.execute("UPDATE pins SET emb=NULL WHERE sig=?", (sig,))  # tenta de novo com o arquivo local
        c.execute("UPDATE pins SET phash=NULL WHERE sig=? AND phash=''", (sig,))
        start_probes(c, sig)
        ask = should_ask_focus(c, sig)
    taste_changed()
    wake.set()
    return ask


FOCUS_ASK_UNTIL = 30   # depois de responder isso tudo, pergunta só às vezes (30% dos salvos)


def should_ask_focus(c, sig):
    pin = get_pin(c, sig)
    if not pin or len(focus_options(pin, c)) < 2 or c.execute("SELECT 1 FROM focus WHERE sig=?", (sig,)).fetchone():
        return False
    answered = c.execute("SELECT COUNT(DISTINCT sig) FROM focus").fetchone()[0]
    return random.random() < max(0.3, 1 - answered / FOCUS_ASK_UNTIL)


def set_focus(sig, terms):
    with db_lock, db() as c:
        pin = get_pin(c, sig)
        if not pin:
            raise KeyError("pin desconhecido")
        ok = set(focus_options(pin, c)) | {VISUAL_FOCUS}
        terms = [t for t in dict.fromkeys(terms or []) if t in ok]
        c.execute("DELETE FROM focus WHERE sig=?", (sig,))
        now = time.time()
        c.executemany("INSERT INTO focus(sig, term, at) VALUES(?,?,?)", [(sig, t, now) for t in terms])
        if terms:
            c.execute("UPDATE probes SET done=1 WHERE sig=?", (sig,))
    taste_changed()
    return terms


def note_view(sig, ms):
    secs = max(0.0, min(float(ms) / 1000, 120.0))     # aba esquecida aberta não conta como 1 h olhando
    with db_lock, db() as c:
        c.execute("UPDATE pins SET opens=COALESCE(opens,0)+1, dwell=COALESCE(dwell,0)+?, opened_at=? WHERE sig=?",
                  (secs, time.time(), sig))
    taste_changed()


def note_seen(sigs):
    sigs = [s for s in (sigs or []) if isinstance(s, str)][:200]
    if sigs:
        with db_lock, db() as c:
            c.executemany("UPDATE pins SET seen_at=? WHERE sig=? AND seen_at IS NULL",
                          [(time.time(), s) for s in sigs])


def unsave_pin(sig, cid):
    with db_lock, db() as c:
        r = c.execute("SELECT file FROM saves WHERE sig=? AND collection_id=?", (sig, cid)).fetchone()
        if not r:
            return
        c.execute("DELETE FROM saves WHERE sig=? AND collection_id=?", (sig, cid))
    taste_changed()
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
                    if qs.get("col"):
                        return self.send(200, collection_feed(int(qs["col"]), int(qs.get("page", 0))))
                    return self.send(200, build_feed(int(qs.get("n", 30))))
                if path == "/api/collections":
                    return self.send(200, list_collections())
                if path == "/api/collection":
                    return self.send(200, collection_pins(int(qs["id"])))
                if path == "/api/interests":
                    with db_lock, db() as c:
                        return self.send(200, [r["topic"] for r in c.execute(
                            "SELECT topic FROM interests ORDER BY added")])
                if path == "/api/why":
                    return self.send(200, explain(qs["sig"]))
                if path == "/api/focus":
                    with db_lock, db() as c:
                        pin = get_pin(c, qs["sig"])
                        if not pin:
                            raise KeyError("pin desconhecido")
                        return self.send(200, {"options": focus_options(pin, c),
                                               "chosen": sorted(focus_map(c).get(qs["sig"], ()))})
                if path == "/api/avoid":
                    with db_lock, db() as c:
                        return self.send(200, [r["topic"] for r in c.execute(
                            "SELECT topic FROM avoid ORDER BY added")])
                if path == "/api/reddit/status":
                    return self.send(200, reddit.status())
                if path == "/api/lan":
                    u = lan_url()
                    return self.send(200, {"url": u, "qr": qr_svg(u) if u else None})
                if path == "/api/profile":
                    with db_lock, db() as c:
                        merged = {}
                        for k, v in load_weights(c).items():   # tag e palavra iguais: fica a de maior peso
                            if abs(v) > abs(merged.get(k[2:], 0.0)):
                                merged[k[2:]] = v
                        top = [{"term": t, "w": round(v, 2)} for t, v in
                               sorted(((t, v) for t, v in merged.items() if v > 0), key=lambda x: -x[1])[:20]]
                        low = [{"term": t, "w": round(v, 2)} for t, v in
                               sorted(((t, v) for t, v in merged.items() if v < 0), key=lambda x: x[1])[:12]]
                        muted = sorted(muted_terms(c))
                        groups = [{"phrases": t["phrases"], "size": t["size"]} for t in visual_topics(c)]
                        aic = {"marked": c.execute("SELECT COUNT(*) FROM pins WHERE ai=1").fetchone()[0],
                               "hidden": c.execute("SELECT COUNT(*) FROM pins WHERE ai=2").fetchone()[0],
                               "need": AI_MIN_MARKS}
                        emb = c.execute("SELECT COUNT(*) FROM pins WHERE length(emb)>0").fetchone()[0]
                        pos, _, neg = taste_vectors(c) if visual.ENABLED else ([], [], [])
                        vis = {"enabled": visual.ENABLED, "error": visual.ERROR, "embedded": emb,
                               "pos": len(pos), "neg": len(neg)}
                        return self.send(200, {"top": top, "low": low, "muted": muted, "groups": groups,
                                               "half_life": HALF_LIFE_DAYS, "ai": aic, "visual": vis, "rede": net.status()})
            else:
                b = self.body()
                if path == "/api/action":
                    return self.send(200, {"status": set_status(b["sig"], b["action"])})
                if path == "/api/save":
                    cid = b.get("collection_id")
                    if not cid:
                        cid = create_collection(b["new_name"])["id"]
                    ask = save_pin(b["sig"], int(cid))
                    return self.send(200, {"ok": True, "collection_id": cid, "ask_focus": bool(ask)})
                if path == "/api/focus":
                    return self.send(200, {"chosen": set_focus(b["sig"], b.get("terms"))})
                if path == "/api/view":
                    note_view(b["sig"], b.get("ms", 0))
                    return self.send(200, {"ok": True})
                if path == "/api/seen":
                    note_seen(b.get("sigs"))
                    return self.send(200, {"ok": True})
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
                if path == "/api/reddit/cookies":
                    # Só do próprio PC (a extensão do Chrome): cookie de sessão não pode vir pela rede.
                    if self.client_address[0] not in ("127.0.0.1", "::1"):
                        return self.send(403, {"error": "só pelo próprio PC"})
                    return self.send(200, {"ok": reddit.set_cookies(b.get("cookies"))})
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
                if path == "/api/ai":
                    with db_lock, db() as c:
                        if not get_pin(c, b["sig"]):
                            raise KeyError("pin desconhecido")
                        c.execute("UPDATE pins SET ai=?, shown=1 WHERE sig=?", (1 if b.get("on", True) else 0, b["sig"]))
                    taste_changed()
                    return self.send(200, {"ok": True, "ai": bool(b.get("on", True))})
                if path == "/api/terms/mute":
                    t = b["term"].strip().lower()[:120]
                    if t:
                        with db_lock, db() as c:
                            c.execute("INSERT OR IGNORE INTO muted VALUES(?)", (t,))
                        taste_changed()
                    return self.send(200, {"ok": True})
                if path == "/api/terms/unmute":
                    with db_lock, db() as c:
                        c.execute("DELETE FROM muted WHERE term=?", (b["term"],))
                    taste_changed()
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
