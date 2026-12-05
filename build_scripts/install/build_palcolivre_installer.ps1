# Gera dist\PalcoLivre-<versao>-setup.exe (precisa do Inno Setup: winget install JRSoftware.InnoSetup).
Param([string]$Version = "")
$ErrorActionPreference = "Stop"
$repo = Resolve-Path (Join-Path $PSScriptRoot "..\..")

$iscc = @(
    (Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source),
    (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
    (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup nao encontrado. Instale com: winget install -e --id JRSoftware.InnoSetup" }

if (-not $Version) {
    $m = Select-String -Path (Join-Path $repo "pikaraoke\version.py") -Pattern '__version__\s*=\s*"([^"]+)"'
    $Version = $m.Matches[0].Groups[1].Value
}

# O instalador leva o codigo do ultimo commit (sem .venv, musicas nem lixo local).
$stage = Join-Path $repo "dist\stage"
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Path $stage -Force | Out-Null
$tar = Join-Path $repo "dist\stage.tar"
git -C $repo archive --format=tar -o $tar HEAD
tar -xf $tar -C $stage
Remove-Item $tar

& $iscc "/DAppVersion=$Version" "/DStageDir=$stage" (Join-Path $PSScriptRoot "palcolivre.iss")
if ($LASTEXITCODE -ne 0) { throw "Falha ao compilar o instalador." }
Write-Host "Instalador: $(Join-Path $repo "dist\PalcoLivre-$Version-setup.exe")" -ForegroundColor Green
