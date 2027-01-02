@echo off
chcp 65001 >nul
title PinLocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" python setup.py
if not exist "models\clip-vision-q.onnx" python setup.py
if not exist "models\ia-reforco-i8.onnx" python setup.py
set PY=python
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
"%PY%" -c "import qrcode" 2>nul || "%PY%" -m pip install -q --disable-pip-version-check qrcode
rem --lan: libera o acesso pelo celular no mesmo Wi-Fi e mostra o link/QR code aqui na janela
"%PY%" server.py --lan %*
pause
