# PalcoLivre — Inicializador Rápido para Windows (PowerShell)
$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPython = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$SongsDir = Join-Path $ProjectDir "musicas"

# Recarrega o PATH do sistema: programas instalados depois que o terminal abriu (ex.: FFmpeg) ficam visiveis
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")

# FFmpeg/Deno/uv: usa os da pasta do projeto ou os da versao instalada do Palco Livre, se existirem
foreach ($base in @((Join-Path $ProjectDir "tools"), (Join-Path $env:LOCALAPPDATA "Programs\PalcoLivre\tools"))) {
    foreach ($sub in @("ffmpeg", "deno", "uv")) {
        $dir = Join-Path $base $sub
        if (Test-Path $dir) { $env:Path = "$dir;$env:Path" }
    }
}

# Sem FFmpeg em lugar nenhum (computador novo): instala pelo winget e recarrega o PATH
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Host "FFmpeg nao encontrado. Instalando pelo winget (so na primeira vez)..." -ForegroundColor Yellow
    winget install --id Gyan.FFmpeg -e --silent --accept-package-agreements --accept-source-agreements
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User") + ";" + $env:Path
    if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
        Write-Host "Nao consegui instalar o FFmpeg. Instale manualmente (https://www.ffmpeg.org) e rode de novo." -ForegroundColor Red
        exit 1
    }
}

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

# Mesma janela da versao instalada (normal, que maximiza e entra/sai da tela cheia com F11);
# sem isso o navegador abre em modo quiosque, preso em tela cheia.
if ($args -notcontains "--window-size" -and $args -notcontains "--headless" -and $args -notcontains "--hide-splash-screen") {
    $args = @("--window-size", "1280,720") + $args
}

$PikaraokeExe = Join-Path $ProjectDir ".venv\Scripts\pikaraoke.exe"
if (Test-Path $PikaraokeExe) {
    $exe = $PikaraokeExe
    $exeArgs = @("-d", $SongsDir, "--preferred-language", "pt_BR", "--quit-on-window-close") + $args
} else {
    $exe = $VenvPython
    $exeArgs = @("-m", "pikaraoke.app", "-d", $SongsDir, "--preferred-language", "pt_BR", "--quit-on-window-close") + $args
}

# Roda o servidor como processo filho para poder encerrar ele INTEIRO (com o ffmpeg e os
# processos dele) ao fechar, mesmo que o Ctrl+C nao consiga parar o servidor sozinho.
$server = Start-Process -FilePath $exe -ArgumentList $exeArgs -NoNewWindow -PassThru
try {
    $server.WaitForExit()
    $exitCode = $server.ExitCode
} finally {
    if (-not $server.HasExited) {
        Write-Host "Encerrando o Palco Livre..." -ForegroundColor DarkYellow
    }
    & taskkill /PID $server.Id /T /F 2>$null | Out-Null
}
exit $exitCode
