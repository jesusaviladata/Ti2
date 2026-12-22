@echo off
setlocal EnableExtensions
title Comprobador de respaldos - Data Express
cd /d "%~dp0"

if not exist "%~dp0installer\Install-BackupVerifier.ps1" (
    echo ERROR: no se encontro installer\Install-BackupVerifier.ps1. Extraiga todo el ZIP.
    pause
    exit /b 2
)

fltmc >nul 2>&1
if not "%errorlevel%"=="0" (
    echo Solicitando permisos de administrador...
    powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    if not "%errorlevel%"=="0" exit /b 3
    exit /b 0
)

echo Ejecute esto en el servidor de RESPALDOS, no en el del agente.
echo.
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0installer\Install-BackupVerifier.ps1"
set "RESULT=%errorlevel%"
echo.
if not "%RESULT%"=="0" (
    echo ERROR: no se pudo instalar el comprobador. Revise el detalle de arriba.
    pause
    exit /b %RESULT%
)
echo LISTO.
pause
exit /b 0
