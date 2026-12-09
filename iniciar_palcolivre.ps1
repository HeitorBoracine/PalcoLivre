# PalcoLivre — Inicializador Rápido para Windows (PowerShell)
$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPython = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$SongsDir = Join-Path $ProjectDir "musicas"

# Recarrega o PATH do sistema: programas instalados depois que o terminal abriu (ex.: FFmpeg) ficam visiveis
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")

if (-not (Test-Path $SongsDir)) {
    New-Item -ItemType Directory -Path $SongsDir | Out-Null
}

if (-not (Test-Path $VenvPython)) {
    Write-Host "Criando ambiente virtual Python (.venv)..." -ForegroundColor Yellow
    python -m venv (Join-Path $ProjectDir ".venv")
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -e $ProjectDir numpy
}

# Detecta o mesmo IP real da rede local usado no QR Code (ignora WSL, VirtualBox e VPN)
$localIp = (& $VenvPython -c "from pikaraoke.lib.network import get_ip; from pikaraoke.lib.get_platform import get_platform; print(get_ip(get_platform()))" 2>$null)
if (-not $localIp) { $localIp = "localhost" }

Write-Host ""
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "   🎤 Palco Livre — Karaokê Open Source Completo (PT-BR)  " -ForegroundColor Yellow
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  Pasta de músicas locais : $SongsDir"
Write-Host "  Tela da TV (/splash)    : http://localhost:5555/splash" -ForegroundColor Green
Write-Host "  Modo Operador (Notebook): http://localhost:5555/operator" -ForegroundColor Green
Write-Host "  Celular dos Convidados  : https://${localIp}:5443 (HTTPS automático)" -ForegroundColor Magenta
Write-Host "  Microfone Celular HTTPS : https://${localIp}:5443/mic" -ForegroundColor Magenta
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  Dica: Se os celulares nao abrirem pelo Wi-Fi, libere as" -ForegroundColor DarkGray
Write-Host "  portas TCP 5555 e 5443 no Firewall do Windows." -ForegroundColor DarkGray
Write-Host ""

# Encerra qualquer instância anterior do Palco Livre que já esteja usando a porta 5555
$existingConns = Get-NetTCPConnection -LocalPort 5555 -State Listen -ErrorAction SilentlyContinue
if ($existingConns) {
    $existingPids = $existingConns | Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($p in $existingPids) {
        Write-Host "Encerrando instância anterior do Palco Livre (PID $p)..." -ForegroundColor DarkYellow
        Stop-Process -Id $p -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 800
}

$PikaraokeExe = Join-Path $ProjectDir ".venv\Scripts\pikaraoke.exe"
if (Test-Path $PikaraokeExe) {
    & $PikaraokeExe -d $SongsDir --preferred-language pt_BR @args
} else {
    & $VenvPython -m pikaraoke.app -d $SongsDir --preferred-language pt_BR @args
}
