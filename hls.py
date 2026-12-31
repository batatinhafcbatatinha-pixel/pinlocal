"""Junta um vídeo HLS do Pinterest num MP4 comum, sem recomprimir e sem depender de nada instalado.

Alguns vídeos só existem em HLS: um arquivo com a imagem e outro com o som, os dois em MP4 fragmentado (CMAF).
O navegador não toca isso direto, mas basta pôr as duas trilhas no mesmo cabeçalho e intercalar os fragmentos.
"""
import re
import struct
import urllib.parse

MAX_WIDTH = 1080


def _boxes(b):
    out, o = [], 0
    while o + 8 <= len(b):
        n, tipo = struct.unpack(">I4s", b[o:o + 8])
        if n == 1:
            n = struct.unpack(">Q", b[o + 8:o + 16])[0]
        if n == 0:
            n = len(b) - o
        if n < 8 or o + n > len(b):
            raise ValueError("vídeo incompleto")
        out.append((tipo, b[o:o + n]))
        o += n
    return out


def _box(tipo, corpo):
    return struct.pack(">I4s", len(corpo) + 8, tipo) + corpo


def _filhos(caixas, tipo):
    return _boxes(next(b for t, b in caixas if t == tipo)[8:])


def _fragmentos(caixas):
    """[moof + mdat] na ordem."""
    out, moof = [], None
    for t, b in caixas:
        if t == b"moof":
            moof = b
        elif t == b"mdat" and moof:
            out.append((moof, b))
            moof = None
    return out


def _trilha(trak):
    tkhd = next(b for t, b in _boxes(trak[8:]) if t == b"tkhd")
    return struct.unpack(">I", tkhd[28:32] if tkhd[8] == 1 else tkhd[20:24])[0]


def _numerar(moof, n):
    """Os fragmentos precisam estar numerados em sequência (mfhd)."""
    i = moof.index(b"mfhd") + 8
    return moof[:i] + struct.pack(">I", n) + moof[i + 4:]


def juntar(video, audio=None):
    """bytes do vídeo (+ som) fragmentados -> bytes de um MP4 só."""
    partes = [_boxes(x) for x in (video, audio) if x]
    moovs = [_filhos(p, b"moov") for p in partes]
    traks = [b for m in moovs for t, b in m if t == b"trak"]
    if len({_trilha(t) for t in traks}) != len(traks):
        raise ValueError("vídeo e som com o mesmo número de trilha")
    mvex = [_filhos(m, b"mvex") for m in moovs]
    trex = [b for m in mvex for t, b in m if t == b"trex"]
    mehd = [b for t, b in mvex[0] if t == b"mehd"]
    mvhd = next(b for t, b in moovs[0] if t == b"mvhd")
    out = [next(b for t, b in partes[0] if t == b"ftyp"),
           _box(b"moov", b"".join([mvhd, *traks, _box(b"mvex", b"".join(mehd + trex))]))]
    filas, n = [_fragmentos(p) for p in partes], 0
    if not filas[0]:
        raise ValueError("vídeo sem fragmentos")
    for i in range(max(map(len, filas))):
        for f in filas:
            if i < len(f):
                n += 1
                out += [_numerar(f[i][0], n), f[i][1]]
    return b"".join(out)


def _arquivo(url, get):
    """A lista de cada trilha aponta sempre pro mesmo arquivo, em faixas de bytes."""
    nomes = {x.strip() for x in get(url).decode().splitlines() if x.strip() and not x.startswith("#")}
    if len(nomes) != 1:
        raise ValueError("formato de HLS desconhecido")
    return get(urllib.parse.urljoin(url, nomes.pop()))


def baixar(url, get):
    """url: lista .m3u8 principal; get(url) -> bytes."""
    lista = get(url).decode()
    versoes = [(int(w), u) for w, u in re.findall(r"RESOLUTION=(\d+)x\d+[^\n]*\n([^#\s]\S*)", lista)]
    if not versoes:
        raise ValueError("lista HLS sem vídeo")
    melhor = max([v for v in versoes if v[0] <= MAX_WIDTH] or [min(versoes)])[1]
    som = re.search(r'TYPE=AUDIO[^\n]*URI="([^"]+)"', lista)
    return juntar(_arquivo(urllib.parse.urljoin(url, melhor), get),
                  _arquivo(urllib.parse.urljoin(url, som[1]), get) if som else None)
