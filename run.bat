@echo off
setlocal
cd /d %~dp0
set PY="C:\Users\SISTEMAS3\miniconda3\python.exe"

echo ============================================
echo   DB System - Instalando/actualizando dependencias
echo ============================================
%PY% -m pip install -r requirements.txt

if errorlevel 1 (
    echo.
    echo Hubo un error instalando las dependencias. Revisa el mensaje de arriba.
    pause
    exit /b 1
)

echo.
echo ============================================
echo   Iniciando DB System...
echo ============================================
%PY% app.py

pause
