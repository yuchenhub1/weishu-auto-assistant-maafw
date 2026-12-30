# 实验版构建脚本：把 MaaFW Windows 运行库/OCR模型 与 MaaOCR 资金读取一起打进单文件exe。
# 只在本实验目录使用；正式版构建脚本仍是 build_exe.ps1，不依赖 MaaFW。
param(
    [string]$Python = "python",
    [string]$Deps = ""
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
if (-not $Deps) {
    throw "请通过 -Deps 指定包含 maa 等构建依赖的目录，例如：.\build_maafw_exe.ps1 -Python <python.exe> -Deps <依赖目录>"
}
$runtime = Join-Path $PSScriptRoot "maafw_lab\runtime"
$pyArgs = @(
    "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
    "--name", "卫戍自动倒转助手", "--icon", "assets\icon.ico",
    "--add-data", "assets;assets",
    # PyInstaller的--collect-all对通过--paths引入的maa包识别不稳，直接显式带上DLL目录
    "--add-data", "$runtime\maa\bin;maa\bin",
    "--add-data", "$runtime\pilot_resource\model\ocr;maafw_lab\runtime\pilot_resource\model\ocr",
    "--add-data", "$PSScriptRoot\maafw_lab\samples;maafw_lab\samples",
    "--runtime-tmpdir", ".\runtime_tmp",
    "--paths", $Deps, "--paths", $runtime,
    "--collect-submodules", "maa", "--hidden-import", "maa_money_ocr",
    "--distpath", ".\_build_dist", "--workpath", ".\_build_work", "--specpath", ".",
    "auto_clicker.py"
)
$env:PYTHONPATH = $Deps
& $Python @pyArgs
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }
Copy-Item -LiteralPath ".\_build_dist\卫戍自动倒转助手.exe" -Destination ".\卫戍自动倒转助手.exe" -Force
Write-Host "完成：$PSScriptRoot\卫戍自动倒转助手.exe（实验版）"
Write-Host "可设置 MAAFW_SELFTEST_OUT 后运行 exe --maa-self-test 做无GUI的冻结OCR自检。"
