# TokenDeck Windows 本地打包脚本（在 Windows 上运行）
# 用法：powershell -ExecutionPolicy Bypass -File app\build_windows.ps1
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

python -m pip install --upgrade pip
python -m pip install -r requirements-build.txt

$Dist = Join-Path $Root "dist_windows"
$Work = Join-Path $Root "build_windows"
if (Test-Path $Dist) { Remove-Item -Recurse -Force $Dist }
if (Test-Path $Work) { Remove-Item -Recurse -Force $Work }

python -m PyInstaller --noconfirm --clean --distpath $Dist --workpath $Work app\TokenDeck.spec
Write-Host "已生成：$Dist\TokenDeck\TokenDeck.exe"
