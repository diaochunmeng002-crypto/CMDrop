$ErrorActionPreference = "Stop"

$projectPython = Join-Path $PSScriptRoot ".build-env\Scripts\python.exe"
if (Test-Path -LiteralPath $projectPython) {
    $pythonPath = $projectPython
} else {
    $python = Get-Command python -ErrorAction SilentlyContinue
    if (-not $python) {
        throw "找不到 python。请从已安装 PyInstaller 的 Windows Python 环境运行此脚本。"
    }
    $pythonPath = $python.Source
}

& $pythonPath -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name "CMDrop" `
    --collect-all "tkinterdnd2" `
    "run.py"

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller 构建失败，退出码：$LASTEXITCODE"
}

Write-Host "构建完成：dist\CMDrop.exe"
