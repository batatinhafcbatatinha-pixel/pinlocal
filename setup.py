"""Instala o aprendizado visual: cria .venv, instala onnxruntime/numpy/pillow e baixa o modelo CLIP (~85 MB).
Roda uma vez só (o iniciar.bat chama sozinho). Se falhar, o PinLocal funciona do mesmo jeito, só com as tags.
"""
import glob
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
    print("Pronto." if works() else "Terminado com avisos (veja acima).")


if __name__ == "__main__":
    main()
