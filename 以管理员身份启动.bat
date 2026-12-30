@echo off
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~dp0卫戍自动倒转助手.exe' -WorkingDirectory '%~dp0' -Verb RunAs"
