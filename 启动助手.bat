@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "runtime_tmp" mkdir "runtime_tmp"
set "TEMP=%~dp0runtime_tmp"
set "TMP=%~dp0runtime_tmp"
start "" "%~dp0卫戍自动倒转助手.exe"
