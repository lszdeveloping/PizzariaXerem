@echo off
setlocal
cd /d "%~dp0"
title Emporio do Xerem - Sistema de Vendas

echo ==============================================
echo   EMPORIO DO XEREM - Sistema de Vendas
echo ==============================================
echo.

REM Usa um Python funcional, evitando confundir o atalho da Microsoft Store.
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 (
    py -3 iniciar.py
    goto resultado
)
python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 (
    python iniciar.py
    goto resultado
)
where uv >nul 2>&1
if not errorlevel 1 (
    uv run --no-project --python 3.12 python iniciar.py
    goto resultado
)

echo [ERRO] Python 3.10 ou superior nao encontrado.
echo Instale o Python e marque "Add Python to PATH".
echo.
pause
exit /b 1

:resultado
if errorlevel 1 (
    echo.
    pause
    exit /b 1
)
exit /b 0
