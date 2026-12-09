@echo off
rem Double-click launcher for passthrough.ps1 (bypasses execution-policy hassle).
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0passthrough.ps1" %*
if "%1"=="" pause
