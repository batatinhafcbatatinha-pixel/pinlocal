"""Aprendizado pela imagem: CLIP (ViT-B/32, versão quantizada) rodando local via onnxruntime.

Cada imagem vira um vetor de 512 números que representa o visual dela (estilo, cor,
composição, assunto). Imagens parecidas ficam com vetores parecidos.
Se as dependências ou o modelo não estiverem instalados, o app funciona só com as tags.
"""
import contextlib
import importlib.util
import io
import os
import threading

import net

ROOT = os.path.dirname(os.path.abspath(__file__))
MODEL = os.path.join(ROOT, "models", "clip-vision-q.onnx")

try:
    import numpy as np
    from PIL import Image
    HAVE_PIL = True   # basta isso pro detector de duplicatas (hash perceptual)
except Exception as e:  # noqa: BLE001
    HAVE_PIL, _pil_err = False, e

# onnxruntime is only located here, not imported: importing it costs ~0.2-2 s and ~18 MB at
# startup, and it is only needed when a new image has to be embedded (see _session).
try:
    if not HAVE_PIL:
        raise _pil_err
    if importlib.util.find_spec("onnxruntime") is None:
        raise ModuleNotFoundError("No module named 'onnxruntime'")
    ENABLED = os.path.exists(MODEL)
    ERROR = None if ENABLED else "modelo não encontrado (rode setup.py)"
except Exception as e:  # noqa: BLE001
    ENABLED, ERROR = False, f"{type(e).__name__}: {e}"

_sess = None
_sess_lock = threading.Lock()


class Vez:
    """Trava com prioridade: enquanto alguém urgente (a tela) espera, o trabalho de fundo não pega a vez."""

    def __init__(self):
        self._cond, self._ocupada, self._urgentes = threading.Condition(), False, 0

    @contextlib.contextmanager
    def __call__(self, urgente=False):
        with self._cond:
            self._urgentes += urgente
            try:
                self._cond.wait_for(lambda: not self._ocupada and (urgente or not self._urgentes))
                self._ocupada = True
            finally:
                self._urgentes -= urgente
        try:
            yield
        finally:
            with self._cond:
                self._ocupada = False
                self._cond.notify_all()


VEZ = Vez()   # uma rede por vez no processador (CLIP e filtro de IA): juntas, as duas ficam bem mais lentas
_idle_timer = None
IDLE_RELEASE = 600   # seconds without embedding before the model (~100 MB of RAM) is released
DIM = 512


def _release_session():
    global _sess
    with _sess_lock:
        _sess = None   # a run() still in progress keeps its own reference


def _session():
    global _sess, _idle_timer, ENABLED, ERROR
    with _sess_lock:
        if _sess is None:
            try:
                import onnxruntime as ort
            except Exception as e:  # noqa: BLE001
                # Same outcome as a failed import at startup: tag-only mode from now on.
                ENABLED, ERROR = False, f"{type(e).__name__}: {e}"
                raise
            so = ort.SessionOptions()
            so.intra_op_num_threads = max(1, (os.cpu_count() or 2) - 1)  # deixa um núcleo livre pro resto
            _sess = ort.InferenceSession(MODEL, so, providers=["CPUExecutionProvider"])
        if _idle_timer is not None:
            _idle_timer.cancel()
        _idle_timer = threading.Timer(IDLE_RELEASE, _release_session)
        _idle_timer.daemon = True
        _idle_timer.start()
        return _sess


def _prep(img):
    mean = np.array([0.48145466, 0.4578275, 0.40821073], np.float32)
    std = np.array([0.26862954, 0.26130258, 0.27577711], np.float32)
    img = img.convert("RGB")
    w, h = img.size
    sc = 224 / min(w, h)
    img = img.resize((max(224, round(w * sc)), max(224, round(h * sc))), Image.BICUBIC)
    w, h = img.size
    l, t = (w - 224) // 2, (h - 224) // 2
    a = (np.asarray(img.crop((l, t, l + 224, t + 224)), np.float32) / 255 - mean) / std
    return a.transpose(2, 0, 1)


def small_url(url):
    return url.replace("/474x/", "/236x/").replace("/736x/", "/236x/").replace("/originals/", "/236x/")


def fetch_image(url):
    return Image.open(io.BytesIO(net.get_bytes(url)))


def embed(images):
    """Lista de PIL.Image -> matriz (n, 512) normalizada (float32)."""
    x = np.stack([_prep(i) for i in images])
    with VEZ(urgente=not net.is_bg()):
        e = _session().run(None, {"pixel_values": x})[0].astype(np.float32)
    return e / np.linalg.norm(e, axis=1, keepdims=True)


def dhash(img, size=8):
    """Hash perceptual (dHash, 64 bits em hex): a mesma imagem em outra resolução,
    recomprimida ou levemente redimensionada dá um hash igual ou quase igual."""
    g = np.asarray(img.convert("L").resize((size + 1, size), Image.BILINEAR), np.int16)
    bits = (g[:, 1:] > g[:, :-1]).flatten()
    return "%016x" % int("".join("1" if b else "0" for b in bits), 2)


def hamming(a, b):
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def to_blob(v):
    return v.astype(np.float16).tobytes()


def from_blob(b):
    return np.frombuffer(b, dtype=np.float16).astype(np.float32)


def visual_scores(cand, pos, pos_w, neg):
    """Pontua candidatos pelo visual (compatível com chamadas simples).

    cand: (n,512)  pos: (p,512) com pesos pos_w  neg: (q,512)
    Retorna (score, sim_neg_max).
    """
    n = len(cand)
    score = np.zeros(n, np.float32)
    if len(pos):
        s = (cand @ pos.T) * (pos_w[None, :] / pos_w.max()) ** 0.5
        k = min(3, s.shape[1])
        score = np.sort(s, axis=1)[:, -k:].mean(axis=1)
    negmax = np.full(n, -1.0, np.float32)
    if len(neg):
        negmax = (cand @ neg.T).max(axis=1)
        score = score - 0.6 * np.maximum(negmax - 0.5, 0)
    return score, negmax


def cluster_interests(X, weights, max_clusters=24, sim_merge=0.89, iters=15):
    """Agrupamento multi-interesse (estilo PinnerSage): k-means esférico ponderado com
    inicialização farthest-point para preservar nichos pequenos ao lado de coleções grandes.
    Retorna lista de dicts {centroid, indices, weight, size} ordenada por peso."""
    n = len(X)
    if n == 0:
        return []
    # Com pouco histórico, não mistura interesses distintos num único centroide.
    # O seeding e a fusão abaixo continuam juntando imagens realmente parecidas.
    k = min(max_clusters, n if n <= 3 else max(1, round(n ** 0.52)))
    if k == 1:
        v = (X * weights[:, None]).sum(0)
        norm = float(np.linalg.norm(v)) or 1.0
        return [{"centroid": (v / norm).astype(np.float32), "indices": np.arange(n),
                 "weight": float(weights.sum()), "size": n}]

    # Farthest-point seeding: começa no pin mais forte e escolhe os próximos mais distantes
    # visualmente entre os que ainda estão abaixo do limiar de duplicata (garante nichos pequenos).
    first = int(np.argmax(weights))
    centers_idx = [first]
    max_sim = X @ X[first]
    bonus = 0.04 * np.log1p(np.maximum(weights, 0.0))
    for _ in range(1, k):
        elig = np.where(max_sim < 0.90)[0]
        if len(elig) == 0:
            break
        cand_score = max_sim[elig] - bonus[elig]
        nxt = int(elig[int(np.argmin(cand_score))])
        centers_idx.append(nxt)
        max_sim = np.maximum(max_sim, X @ X[nxt])

    C = X[centers_idx].copy()
    k = len(C)
    for _ in range(iters):
        lab = (X @ C.T).argmax(1)
        for j in range(k):
            m = lab == j
            if m.any():
                v = (X[m] * weights[m, None]).sum(0)
                norm = float(np.linalg.norm(v)) or 1.0
                C[j] = v / norm
    lab = (X @ C.T).argmax(1)

    # Junta clusters muito parecidos (similaridade >= sim_merge) ou ruído solitário (size==1 perto de outro)
    merged_map = list(range(k))
    for i in range(k):
        if merged_map[i] != i or not (lab == i).any():
            continue
        for j in range(i + 1, k):
            if merged_map[j] != j or not (lab == j).any():
                continue
            if float(C[i] @ C[j]) >= sim_merge:
                merged_map[j] = i

    if n >= 20:
        for i in range(k):
            if merged_map[i] == i and int((lab == i).sum()) == 1:
                others = [j for j in range(k) if j != i and merged_map[j] == j and (lab == j).any()]
                if others:
                    best_j = max(others, key=lambda j: float(C[i] @ C[j]))
                    if float(C[i] @ C[best_j]) >= 0.72:
                        merged_map[i] = best_j

    clusters = []
    for i in range(k):
        if merged_map[i] != i:
            continue
        members = [j for j in range(k) if merged_map[j] == i]
        mask = np.isin(lab, members)
        idx = np.where(mask)[0]
        if len(idx) == 0:
            continue
        v = (X[idx] * weights[idx, None]).sum(0)
        norm = float(np.linalg.norm(v)) or 1.0
        clusters.append({
            "centroid": (v / norm).astype(np.float32),
            "indices": idx,
            "weight": float(weights[idx].sum()),
            "size": int(len(idx)),
        })
    clusters.sort(key=lambda c: -c["weight"])
    return clusters


def multi_visual_scores(cand, pos, pos_w, clusters, neg=None, neg_w=None, sess=None, sess_w=None):
    """Pontuação visual calibrada multi-interesse + intenção de sessão + margem negativa.

    Retorna (pos_score, sess_score, neg_pen, neg_max, best_cluster).
    """
    n = len(cand)
    pos_score = np.zeros(n, np.float32)
    best_cluster = np.full(n, -1, np.int32)

    if len(pos) and clusters:
        max_log_w = max(float(np.log1p(c["weight"])) for c in clusters) or 1.0
        c_scores = np.empty((n, len(clusters)), np.float32)
        for j, cl in enumerate(clusters):
            idx = cl["indices"]
            cent_sim = cand @ cl["centroid"]
            mw = pos_w[idx]
            msim = (cand @ pos[idx].T) * ((mw / (mw.max() or 1.0)) ** 0.25)[None, :]
            k = min(3, len(idx))
            topk = np.sort(msim, axis=1)[:, -k:].mean(axis=1)
            # Fator suave [0.92, 1.06] pra clusters consolidados vencerem ruído de 1 pin, sem esmagar nichos
            factor = 0.92 + 0.14 * (float(np.log1p(cl["weight"])) / max_log_w)
            c_scores[:, j] = (0.50 * cent_sim + 0.50 * topk) * factor
        best_cluster = c_scores.argmax(axis=1).astype(np.int32)
        pos_score = c_scores[np.arange(n), best_cluster]

    sess_score = np.zeros(n, np.float32)
    if sess is not None and len(sess):
        sw = sess_w if sess_w is not None and len(sess_w) else np.ones(len(sess), np.float32)
        ssim = (cand @ sess.T) * ((sw / (sw.max() or 1.0)) ** 0.35)[None, :]
        ks = min(3, len(sess))
        sess_score = np.sort(ssim, axis=1)[:, -ks:].mean(axis=1)

    neg_pen = np.zeros(n, np.float32)
    neg_max = np.full(n, -1.0, np.float32)
    if neg is not None and len(neg):
        nw = neg_w if neg_w is not None and len(neg_w) else np.ones(len(neg), np.float32)
        nsim_raw = cand @ neg.T
        neg_max = nsim_raw.max(axis=1)
        nsim_w = nsim_raw * ((nw / (nw.max() or 1.0)) ** 0.35)[None, :]
        kn = min(3, len(neg))
        neg_topk = np.sort(nsim_w, axis=1)[:, -kn:].mean(axis=1)
        # Penaliza tanto proximidade a cluster de rejeitados quanto margem negativa vs melhor positivo
        margin_pen = np.where(neg_max > 0.58, np.maximum(neg_max - pos_score + 0.04, 0.0), 0.0)
        neg_pen = 0.55 * np.maximum(neg_topk - 0.52, 0.0) + 0.45 * margin_pen

    return pos_score, sess_score, neg_pen, neg_max, best_cluster



# ------------------------------------------------- ajuste fino do gosto
# Todo vetor do CLIP carrega uma parte comum a qualquer imagem, que faz tudo parecer meio parecido. Tirar essa
# média deixa só o que diferencia uma imagem da outra (parte 1). Com rejeições suficientes, uma regressão aprende
# o que separa o que você curte do que rejeita dentro dos mesmos temas (parte 2). Medidas em PERFORMANCE.md.
GOSTO_MIN = 6          # curtidas e rejeições necessárias, de cada, pra ligar a parte 2
GOSTO_MAX = 300        # usa no máximo as de maior peso (as mais recentes), pra treinar em milissegundos
GOSTO_REG = 0.03       # quanto maior, mais cauteloso
GOSTO_PESO = 0.35      # peso da parte 2 na nota
GOSTO_MEIO = 0.2       # semelhança sem a média que não ajuda nem atrapalha
GOSTO_PISO = -0.2      # o ajuste só reordena: não derruba um pin até o limite que esconde

try:
    MEDIA = np.load(os.path.join(ROOT, "clip-media.npy")).astype(np.float32)   # média de 624 pins variados
except Exception:  # noqa: BLE001
    MEDIA = None


def _sem_media(x):
    x = x - MEDIA
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-6)


def _top3(cand, ref):
    return np.sort(cand @ ref.T, axis=1)[:, -3:].mean(axis=1)


def treinar_gosto(pos, pos_w, neg, neg_w):
    """Regressão ridge entre curtidas (+1) e rejeições (-1), com os dois lados pesando igual.
    Retorna (centro, direção) ou None se ainda faltam exemplos."""
    if min(len(pos), len(neg)) < GOSTO_MIN:
        return None
    lados, pesos = [], []
    for x, w in ((pos, pos_w), (neg, neg_w)):
        i = np.argsort(-w, kind="stable")[:GOSTO_MAX]
        w = np.maximum(w[i], 1e-3).astype(np.float64)
        lados.append(x[i])
        pesos.append(w / w.sum() / 2)
    x, w = np.concatenate(lados).astype(np.float64), np.concatenate(pesos)
    y = np.concatenate([np.ones(len(lados[0])), -np.ones(len(lados[1]))])
    centro = w @ x
    x = x - centro
    escala = float(w @ (x ** 2).sum(1)) or 1.0
    a = np.linalg.solve(x @ x.T / escala + GOSTO_REG * np.diag(1 / w), y)
    return centro.astype(np.float32), (x.T @ a / escala).astype(np.float32)


def nota_gosto(modelo, cand):
    """-1 (você rejeitaria) a 1 (você curtiria)."""
    centro, direcao = modelo
    return np.tanh(1.5 * ((cand - centro) @ direcao))


def perfil_gosto(pos, pos_w, neg, neg_w):
    """Prepara o ajuste uma vez por mudança de gosto. None = sem a média (arquivo faltando) ou sem curtidas."""
    if MEDIA is None or not len(pos):
        return None
    return {"pos": _sem_media(pos), "neg": _sem_media(neg) if len(neg) else None,
            "modelo": treinar_gosto(pos, pos_w, neg, neg_w)}


def ajustar_gosto(perfil, cand, nota):
    """Soma o ajuste à nota visual (n,) dos candidatos (n,512)."""
    if perfil is None:
        return nota
    c = _sem_media(cand)
    d = _top3(c, perfil["pos"]) - GOSTO_MEIO
    if perfil["neg"] is not None:
        d = d - 0.5 * _top3(c, perfil["neg"])
    if perfil["modelo"] is not None:
        d = d + GOSTO_PESO * nota_gosto(perfil["modelo"], cand)
    return np.maximum(nota + d, np.minimum(nota, GOSTO_PISO))
