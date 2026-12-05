# Palco Livre: inicia o programa (chamado por PalcoLivre.vbs, sem janela de terminal).
# Atualiza o PATH (para achar o FFmpeg recem-instalado), abre a janela do Palco Livre
# e encerra o servidor quando essa janela for fechada.
Param([Parameter(ValueFromRemainingArguments = $true)]$Rest)
$AppDir = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$dataDir = Join-Path $AppDir "data"
$env:PALCOLIVRE_DATA_DIR = $dataDir
$env:Path = (Join-Path $AppDir "tools\ffmpeg") + ";" + (Join-Path $AppDir "tools\deno") + ";" + (Join-Path $AppDir "tools\uv") + ";" + $env:Path
$Songs = Join-Path ([Environment]::GetFolderPath("MyDocuments")) "PalcoLivre\musicas"
if (-not (Test-Path $Songs)) { New-Item -ItemType Directory -Path $Songs -Force | Out-Null }

# Ja esta aberto: so mostra a janela de novo, sem derrubar a festa em andamento.
if (Get-NetTCPConnection -LocalPort 5555 -State Listen -ErrorAction SilentlyContinue) {
    Start-Process "http://localhost:5555/splash"
    exit 0
}

Set-Location $AppDir
$exe = Join-Path $AppDir ".venv\Scripts\pikaraoke.exe"
if (-not (Test-Path $dataDir)) { New-Item -ItemType Directory -Path $dataDir -Force | Out-Null }
$extra = @()
if ($Rest -notcontains "--window-size" -and $Rest -notcontains "--headless" -and $Rest -notcontains "--hide-splash-screen") {
    $extra += @("--window-size", "1280,720")
}
& $exe -d $Songs --preferred-language pt_BR --quit-on-window-close @extra @Rest *> (Join-Path $dataDir "palcolivre.log")
