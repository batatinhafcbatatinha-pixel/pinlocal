"""Instala o aprendizado visual: cria .venv, instala onnxruntime/numpy/pillow e baixa o modelo CLIP (~85 MB)
e os dois modelos que reconhecem imagem de IA (~115 MB, ver ia.py).
Roda uma vez só (o iniciar.bat chama sozinho). Se falhar, o PinLocal funciona do mesmo jeito, só com as tags.
"""
import glob
import hashlib
import os
import shutil
import subprocess
import sys
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(ROOT, ".venv")
PY = os.path.join(VENV, "Scripts", "python.exe") if os.name == "nt" else os.path.join(VENV, "bin", "python")
MODEL = os.path.join(ROOT, "models", "clip-vision-q.onnx")
MODEL_URL = "https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/main/onnx/vision_model_quantized.onnx"
CHECK = "import onnxruntime, numpy, PIL; print('ok')"


def baixar_ia():
    """Modelos do filtro de IA, conferidos pelo hash. Sem eles o filtro usa só o texto do pin."""
    import ast
    with open(os.path.join(ROOT, "ia.py"), encoding="utf-8") as f:   # lê os valores sem importar (o numpy só existe na .venv)
        v = {getattr(n.targets[0], "id", ""): n.value for n in ast.parse(f.read()).body if isinstance(n, ast.Assign)}
    base = ast.literal_eval(v["_URL"])
    for nome, arquivo, sha in ast.literal_eval(v["MODELOS"]).values():
        destino = os.path.join(ROOT, "models", nome)
        if os.path.exists(destino):
            continue
        print(f"Baixando {nome} (filtro de imagem feita por IA)…")
        try:
            urllib.request.urlretrieve(base + arquivo, destino + ".part")
            with open(destino + ".part", "rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != sha:
                    raise ValueError("arquivo diferente do esperado")
            os.replace(destino + ".part", destino)
            velho = destino.replace("-i8", "")      # versão lenta, de antes
            if os.path.exists(velho):
                os.remove(velho)
        except Exception as e:  # noqa: BLE001
            print(f"  [!] não deu: {e}. O filtro de IA fica só com o texto; rode setup.py de novo depois.")
            if os.path.exists(destino + ".part"):
                os.remove(destino + ".part")


def works():
    return subprocess.run([PY, "-c", CHECK], capture_output=True, text=True).stdout.strip() == "ok"


def fix_old_vcruntime():
    """Alguns PCs têm msvcp140.dll antiga (2015) em System32, e o onnxruntime não carrega com ela.
    Copia uma versão nova (de algum programa instalado) só pra dentro da pasta do onnxruntime."""
    capi = glob.glob(os.path.join(VENV, "Lib", "site-packages", "onnxruntime", "capi"))
    if not capi:
        return False
    cands = []
    for base in [r"C:\Program Files\Mozilla Firefox", r"C:\Program Files\Google\Chrome\Application\*",
                 r"C:\Program Files (x86)\Microsoft\EdgeCore\*", r"C:\Program Files (x86)\Microsoft\Edge\Application\*"]:
        cands += glob.glob(os.path.join(base, "msvcp140.dll"))
    for dll in sorted(cands, key=os.path.getmtime, reverse=True):
        shutil.copy(dll, capi[0])
        if works():
            print(f"  usei msvcp140.dll de {os.path.dirname(dll)}")
            return True
    return False


def main():
    if not os.path.exists(PY):
        print("Criando ambiente .venv…")
        subprocess.check_call([sys.executable, "-m", "venv", VENV])
    if not works():
        print("Instalando onnxruntime, numpy e pillow (só na pasta do projeto)…")
        subprocess.check_call([PY, "-m", "pip", "install", "-q", "--disable-pip-version-check",
                               "onnxruntime", "numpy", "pillow", "qrcode"])
        if not works() and not fix_old_vcruntime():
            print("\n[!] O onnxruntime não carregou. Instale/repare o Visual C++ Redistributable:\n"
                  "    https://aka.ms/vs/17/release/vc_redist.x64.exe  e rode setup.py de novo.\n"
                  "    O PinLocal funciona sem isso, só sem o aprendizado visual.")
    if not os.path.exists(MODEL):
        print("Baixando o modelo visual CLIP (~85 MB)…")
        os.makedirs(os.path.dirname(MODEL), exist_ok=True)
        urllib.request.urlretrieve(MODEL_URL, MODEL + ".part")
        os.replace(MODEL + ".part", MODEL)
    baixar_ia()
    print("Pronto." if works() else "Terminado com avisos (veja acima).")


if __name__ == "__main__":
    main()
