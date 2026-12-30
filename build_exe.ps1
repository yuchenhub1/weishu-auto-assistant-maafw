# 在「卫戍自动倒转助手」目录里重新打包单文件 exe。
# 用法：  .\build_exe.ps1            （默认用 py 启动器）
#         .\build_exe.ps1 -Python "C:\...\python.exe"
param(
    [string]$Python = "py"
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

& $Python -m pip install -r requirements.txt pyinstaller
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

$pyArgs = @(
    "-m", "PyInstaller",
    "--noconfirm", "--clean", "--onefile", "--windowed",
    "--name", "卫戍自动倒转助手",
    "--icon", "assets\icon.ico",
    "--add-data", "assets;assets",
    "--runtime-tmpdir", ".\runtime_tmp",
    "auto_clicker.py"
)
& $Python @pyArgs
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

Copy-Item -LiteralPath "dist\卫戍自动倒转助手.exe" -Destination ".\卫戍自动倒转助手.exe" -Force
Write-Host ""
Write-Host "完成：$PSScriptRoot\卫戍自动倒转助手.exe"
Write-Host "（build\ 与 dist\ 是 PyInstaller 的中间产物，可以删除。）"
