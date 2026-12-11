@echo off
rem Instalador de Cobalt para Windows: doble clic o "install.bat" desde la terminal.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
pause
