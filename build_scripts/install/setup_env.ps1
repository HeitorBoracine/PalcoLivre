# Palco Livre: prepara o ambiente depois que o instalador copia os arquivos.
# Instala FFmpeg/Deno/Visual C++ (via winget, se faltarem), o uv e cria o .venv
# com todas as dependencias. Roda escondido pelo instalador; o registro fica em
# install.log dentro da pasta do programa.
Param([Parameter(Mandatory = $true)][string]$AppDir)

$ErrorActionPreference = "Stop"
$log = Join-Path $AppDir "install.log"
function Say($m) { $line = "[{0}] {1}" -f (Get-Date -Format "HH:mm:ss"), $m; Write-Host $line; Add-Content -Path $log -Value $line }
function Refresh-Path { $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User") }

Set-Content -Path $log -Value "Palco Livre - instalacao"
try {
    $hasWinget = [bool](Get-Command winget -ErrorAction SilentlyContinue)
    $ErrorActionPreference = "Continue"

    function Winget-Install($id, $label) {
        if (-not $hasWinget) { Say "winget indisponivel: pule $label (instale manualmente se faltar)."; return }
        Say "Instalando $label..."
        winget install --id $id -e --silent --accept-source-agreements --accept-package-agreements 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne -1978335189) { Say "Aviso: $label retornou $LASTEXITCODE." }
    }

    # Visual C++ (necessario para gevent/greenlet)
    if ($hasWinget) {
        winget list -e --id "Microsoft.VCRedist.2015+.x64" --accept-source-agreements 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { Winget-Install "Microsoft.VCRedist.2015+.x64" "Visual C++ Redistributable" }
    }
    if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) { Winget-Install "Gyan.FFmpeg" "FFmpeg" }
    if (-not (Get-Command node -ErrorAction SilentlyContinue) -and -not (Get-Command deno -ErrorAction SilentlyContinue)) {
        Winget-Install "DenoLand.Deno" "Deno (necessario para baixar do YouTube)"
    }
    Refresh-Path

    # uv: cria o ambiente Python (baixa o Python sozinho se precisar)
    $uv = (Get-Command uv -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source)
    if (-not $uv) {
        Say "Instalando o uv..."
        powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex" 2>&1 | Out-Null
        Refresh-Path
        foreach ($p in @((Join-Path $HOME ".local\bin\uv.exe"), (Join-Path $env:LOCALAPPDATA "uv\bin\uv.exe"))) {
            if (Test-Path $p) { $uv = $p; break }
        }
    }
    if (-not $uv) { throw "Nao consegui instalar o uv (verifique a internet)." }

    # uv escreve o progresso em stderr; com "Stop" isso viraria erro, entao
    # os comandos nativos rodam com "Continue" e so o codigo de saida decide.
    $ErrorActionPreference = "Continue"
    $venv = Join-Path $AppDir ".venv"
    # Reinstalando por cima (atualizacao): o ambiente ja existe, so se reinstalam as dependencias.
    if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
        Say "Criando o ambiente Python..."
        & $uv venv $venv --python 3.12 --seed --clear 2>&1 | ForEach-Object { Add-Content -Path $log -Value ([string]$_) }
        if ($LASTEXITCODE -ne 0) { throw "Falha ao criar o ambiente Python." }
    }

    Say "Instalando as dependencias (pode levar alguns minutos)..."
    & $uv pip install --python (Join-Path $venv "Scripts\python.exe") -e $AppDir 2>&1 | ForEach-Object { Add-Content -Path $log -Value ([string]$_) }
    if ($LASTEXITCODE -ne 0) { throw "Falha ao instalar as dependencias." }
    $ErrorActionPreference = "Stop"

    Say "Pronto."
    exit 0
} catch {
    Say ("ERRO: " + $_.Exception.Message)
    exit 1
}
