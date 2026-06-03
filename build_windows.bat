@echo off
setlocal

echo ============================================================
echo   Soundboard — Build para Windows
echo ============================================================
echo.

:: Verifica Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERRO] Python nao encontrado. Instale Python 3.10+ e adicione ao PATH.
    pause & exit /b 1
)

:: Instala / atualiza dependencias
echo [1/4] Instalando dependencias...
pip install --upgrade pip >nul
pip install pyinstaller python-rtmidi scipy soundfile numpy sounddevice pydub
if errorlevel 1 (
    echo [ERRO] Falha ao instalar dependencias.
    pause & exit /b 1
)

:: Build PyInstaller (one-file, sem console)
echo.
echo [2/4] Gerando executavel com PyInstaller...
pyinstaller --clean soundboard.spec
if errorlevel 1 (
    echo [ERRO] PyInstaller falhou. Veja o log acima.
    pause & exit /b 1
)

echo.
echo [3/4] Executavel gerado em: dist\Soundboard.exe

:: Verifica se o Inno Setup esta instalado
set ISCC="C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if not exist %ISCC% set ISCC="C:\Program Files\Inno Setup 6\ISCC.exe"

if exist %ISCC% (
    echo.
    echo [4/4] Criando instalador com Inno Setup...
    mkdir installer_output 2>nul
    %ISCC% installer.iss
    if errorlevel 1 (
        echo [AVISO] Inno Setup falhou. O .exe standalone esta em dist\Soundboard.exe
    ) else (
        echo.
        echo ============================================================
        echo   SUCESSO! Instalador gerado em:
        echo   installer_output\Soundboard_Installer.exe
        echo ============================================================
    )
) else (
    echo.
    echo [4/4] Inno Setup nao encontrado.
    echo       Para gerar o instalador:
    echo       1. Baixe Inno Setup em https://jrsoftware.org/isinfo.php
    echo       2. Abra installer.iss e clique em Build ^> Compile
    echo.
    echo   O executavel standalone ja esta disponivel em:
    echo   dist\Soundboard.exe
)

echo.
pause
