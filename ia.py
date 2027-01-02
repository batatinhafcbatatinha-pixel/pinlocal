"""Reconhece imagem feita por IA, rodando local via onnxruntime. Sem conta, sem servidor.

Usa as mesmas duas redes da extensão Peneira (https://github.com/batatinhafcbatatinha-pixel/peneira):
  principal: ViT-S de 384 px, olha as marcas que o gerador deixa nos pixels
  reforco:   SwinV2-B de 256 px, mais lenta, só entra quando a principal fica em dúvida
Redes de s-gehring, treinadas com o OpenFake, CC BY-NC 4.0 (uso não comercial). Os arquivos são os da Peneira,
convertidos pra int8: quase 2x mais rápidos que os originais, com o mesmo acerto.
Se os modelos não estiverem baixados, o filtro fica só com o texto do pin.
"""
import importlib.util
import math
import os
import threading

import visual

np, Image = getattr(visual, "np", None), getattr(visual, "Image", None)
PASTA = os.path.join(visual.ROOT, "models")
_URL = "https://raw.githubusercontent.com/batatinhafcbatatinha-pixel/peneira/fc127650f2a5175ea297f15441db7e326efd87c0/ext/modelo/"
MODELOS = {
    "principal": ("ia-principal-i8.onnx", "principal.onnx",
                  "0b6d4342a9ae6f9edb49714d06779bebbc14e9427455fca9c94119dfa6515ec7"),
    "reforco": ("ia-reforco-i8.onnx", "reforco.onnx",
                "f66d79d4efee9764d71858a7ef0e72ddc00d1d4761bb927639b35d1404eced55"),
}
CORTE = 0.8           # nota a partir da qual o pin some
DESCARTE = -4.0       # abaixo disso é foto real, sem precisar da segunda rede
CERTEZA = 6.7         # acima disso é IA (nota 0,98), sem precisar da segunda rede
OCIOSO = 180          # segundos parado até devolver a memória

ENABLED = bool(visual.HAVE_PIL and importlib.util.find_spec("onnxruntime")
               and all(os.path.exists(os.path.join(PASTA, m[0])) for m in MODELOS.values()))

_sess, _lock, _timer = {}, threading.Lock(), None


def _soltar():
    with _lock:
        _sess.clear()


def _sessao(nome):
    global _timer
    with _lock:
        if nome not in _sess:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = max(1, (os.cpu_count() or 2) - 1)
            _sess[nome] = ort.InferenceSession(os.path.join(PASTA, MODELOS[nome][0]), so, providers=["CPUExecutionProvider"])
        if _timer:
            _timer.cancel()
        _timer = threading.Timer(OCIOSO, _soltar)
        _timer.daemon = True
        _timer.start()
        return _sess[nome]


def _normal(img):
    a = np.asarray(img, np.float32) / 255
    a = (a - np.array([0.485, 0.456, 0.406], np.float32)) / np.array([0.229, 0.224, 0.225], np.float32)
    return a.transpose(2, 0, 1)[None]


def prep_principal(img):
    w, h = img.size
    k = 440 / min(w, h)
    w, h = max(440, round(w * k)), max(440, round(h * k))
    x, y = (w - 384) // 2, (h - 384) // 2
    return _normal(img.resize((w, h), Image.BILINEAR).crop((x, y, x + 384, y + 384)))


def prep_reforco(img):
    return _normal(img.resize((256, 256), Image.BICUBIC))


def analisar(img):
    """PIL.Image -> (a, b): saída crua das duas redes; b é None quando a principal bastou."""
    img = img.convert("RGB")
    a = _rodar("principal", prep_principal(img))
    if a <= DESCARTE or a >= CERTEZA:
        return a, None
    return a, _rodar("reforco", prep_reforco(img))


def _rodar(nome, x):
    s = _sessao(nome)      # abrir a rede demora: fica fora da vez, pra não segurar o feed
    with visual.VEZ():
        return float(s.run(["logits"], {"pixel_values": x})[0].ravel()[0])


def nota(a, b=None):
    """Chance de 0 a 1. Pesos ajustados pelo autor das redes."""
    x = 0.552 * a + 0.1933 if b is None else 0.333 * a + 0.353 * b + 1
    return 1 / (1 + math.exp(-max(-60.0, min(60.0, x))))


def url_grande(url):
    """A miniatura de 236 px perde as marcas do gerador: a análise usa a de 736 px."""
    return url.replace("/236x/", "/736x/").replace("/474x/", "/736x/")
