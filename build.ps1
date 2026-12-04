param(
    [string]$Python = "",
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
Push-Location $PSScriptRoot
try {
    if (-not $Python) {
        if (-not (Test-Path -LiteralPath ".venv/Scripts/python.exe")) {
            py -3.12 -m venv .venv
            if ($LASTEXITCODE -ne 0) { throw "Python 3.12 virtual environment creation failed." }
        }
        $Python = (Resolve-Path -LiteralPath ".venv/Scripts/python.exe").Path
    }
    if (-not $SkipInstall) {
        & $Python -m pip install -r requirements-build.txt
        if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }
    }
    & $Python -m PyInstaller --noconfirm --clean PavingQuantity.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }
    Copy-Item -LiteralPath "README.md" -Destination "dist/PavingQuantity/README.md"
} finally {
    Pop-Location
}
