@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo [错误] 没有找到 Python 启动器 py。请先安装 Python 3.10+ 并勾选 Add to PATH。
  pause
  exit /b 1
)
py -3 -m pip install -r requirements.txt
if errorlevel 1 (
  echo [错误] 依赖安装失败，请检查网络后重试。
  pause
  exit /b 1
)
py -3 auto_clicker.py
if errorlevel 1 pause
