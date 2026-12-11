@echo off
rem Cobalt installer for Windows: double-click it or run "install.bat" from a terminal.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
pause
