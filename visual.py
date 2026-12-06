"""Aprendizado pela imagem: CLIP (ViT-B/32, versão quantizada) rodando local via onnxruntime.

Cada imagem vira um vetor de 512 números que representa o visual dela (estilo, cor,
composição, assunto). Imagens parecidas ficam com vetores parecidos.
Se as dependências ou o modelo não estiverem instalados, o app funciona só com as tags.
"""
import io
import os
import threading
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
MODEL = os.path.join(ROOT, "models", "clip-vision-q.onnx")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

try:
    import numpy as np
    from PIL import Image
    HAVE_PIL = True   # basta isso pro detector de duplicatas (hash perceptual)
except Exception as e:  # noqa: BLE001
    HAVE_PIL, _pil_err = False, e

try:
    if not HAVE_PIL:
        raise _pil_err
    import onnxruntime as ort
    ENABLED = os.path.exists(MODEL)
    ERROR = None if ENABLED else "modelo não encontrado (rode setup.py)"
except Exception as e:  # noqa: BLE001
    ENABLED, ERROR = False, f"{type(e).__name__}: {e}"

_sess = None
_sess_lock = threading.Lock()
DIM = 512


def _session():
    global _sess
    with _sess_lock:
        if _sess is None:
            so = ort.SessionOptions()
            so.intra_op_num_threads = max(1, (os.cpu_count() or 2) - 1)  # deixa um núcleo livre pro resto
            _sess = ort.InferenceSession(MODEL, so, providers=["CPUExecutionProvider"])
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
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://www.pinterest.com/"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return Image.open(io.BytesIO(r.read()))


def embed(images):
    """Lista de PIL.Image -> matriz (n, 512) normalizada (float32)."""
    x = np.stack([_prep(i) for i in images])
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
    """Pontua candidatos pelo visual.

    cand: (n,512)  pos: (p,512) com pesos pos_w (curtido=1, salvo=2)  neg: (q,512)
    Usa vizinhos mais próximos (não a média), porque você pode gostar de estilos bem diferentes
    entre si: um pin só precisa parecer com ALGUNS dos seus favoritos, não com a média deles.
    Retorna (score, sim_neg_max).
    """
    n = len(cand)
    score = np.zeros(n, np.float32)
    if len(pos):
        s = (cand @ pos.T) * pos_w[None, :] / pos_w.max()   # (n, p)
        k = min(3, s.shape[1])
        score = np.sort(s, axis=1)[:, -k:].mean(axis=1)
    negmax = np.full(n, -1.0, np.float32)
    if len(neg):
        negmax = (cand @ neg.T).max(axis=1)
        score = score - 0.6 * np.maximum(negmax - 0.5, 0)
    return score, negmax
