@echo off
setlocal
cd /d "%~dp0"

echo [1/4] A instalar dependencias...
py -m pip install --upgrade pip
if errorlevel 1 goto error
py -m pip install -r requirements.txt
if errorlevel 1 goto error

echo [2/4] A validar imports...
py -c "import sys; sys.path.insert(0, 'src'); import webfaturas.app; print('Imports OK')"
if errorlevel 1 goto error

echo [3/4] A limpar builds anteriores...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [4/4] A gerar executavel unico...
rem Usa o Google Chrome instalado no PC: nao e preciso incluir nenhum navegador.
py -m PyInstaller --noconfirm --clean --onefile --windowed --name WebFaturas ^
  --paths "%CD%\src" --collect-all playwright ^
  --exclude-module PySide6.QtQml --exclude-module PySide6.QtQuick --exclude-module PySide6.QtPdf ^
  run.py
if errorlevel 1 goto error

echo.
echo BUILD CONCLUIDO!
echo Executavel: dist\WebFaturas.exe  (podes partilhar so este ficheiro)
pause
exit /b 0

:error
echo.
echo ERRO durante a instalacao ou compilacao. Copia a mensagem acima.
pause
exit /b 1
