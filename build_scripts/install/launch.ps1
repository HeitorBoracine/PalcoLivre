# Palco Livre: inicia o programa. Atualiza o PATH (para achar o FFmpeg recem-instalado)
# e encerra uma copia anterior que esteja usando a porta 5555.
Param([Parameter(ValueFromRemainingArguments = $true)]$Rest)
$AppDir = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
$Songs = Join-Path ([Environment]::GetFolderPath("MyDocuments")) "PalcoLivre\musicas"
if (-not (Test-Path $Songs)) { New-Item -ItemType Directory -Path $Songs -Force | Out-Null }

$conns = Get-NetTCPConnection -LocalPort 5555 -State Listen -ErrorAction SilentlyContinue
if ($conns) {
    $conns | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 800
}

Set-Location $AppDir
$exe = Join-Path $AppDir ".venv\Scripts\pikaraoke.exe"
$host.UI.RawUI.WindowTitle = "Palco Livre"
& $exe -d $Songs --preferred-language pt_BR @Rest
