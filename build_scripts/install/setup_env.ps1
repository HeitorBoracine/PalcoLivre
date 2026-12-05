# Palco Livre: prepara o ambiente depois que o instalador copia os arquivos.
# Baixa uv, FFmpeg e Deno e cria o .venv com todas as dependencias. Tudo fica dentro
# da pasta do programa (tools, python, .venv, .uv-cache), para a desinstalacao ser
# limpa. Roda escondido pelo instalador; o registro fica em install.log na mesma pasta.
Param([Parameter(Mandatory = $true)][string]$AppDir)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$log = Join-Path $AppDir "install.log"
function Say($m) { $line = "[{0}] {1}" -f (Get-Date -Format "HH:mm:ss"), $m; Write-Host $line; Add-Content -Path $log -Value $line }

$tools = Join-Path $AppDir "tools"

# Baixa um .zip e coloca o(s) executavel(is) dentro de tools\<name>.
# $Exe e o arquivo que prova que a ferramenta ja esta instalada.
function Install-Tool($name, $url, $exe) {
    $dest = Join-Path $tools $name
    if (Test-Path (Join-Path $dest $exe)) { return }
    Say "Baixando $name..."
    $zip = Join-Path $tools ("$name" + [IO.Path]::GetExtension($url))
    $extract = Join-Path $tools "$name.extract"
    New-Item -ItemType Directory -Path $tools -Force | Out-Null
    Remove-Item $extract, $dest -Recurse -Force -ErrorAction SilentlyContinue
    # curl.exe (do Windows) retoma o arquivo parcial se a internet cair no meio.
    & curl.exe -L --fail --silent --show-error --retry 20 --retry-all-errors --retry-delay 3 -C - -o $zip $url
    if ($LASTEXITCODE -ne 0) { throw "Falha ao baixar $name (verifique a internet)." }
    New-Item -ItemType Directory -Path $extract -Force | Out-Null
    # tar do Windows (libarchive) abre .zip e .7z.
    & tar.exe -xf $zip -C $extract
    if ($LASTEXITCODE -ne 0) { throw "Falha ao extrair $name." }
    $found = Get-ChildItem $extract -Recurse -Filter $exe | Select-Object -First 1
    if (-not $found) { throw "Nao encontrei $exe no download de $name." }
    Move-Item $found.Directory.FullName $dest
    Remove-Item $zip, $extract -Recurse -Force -ErrorAction SilentlyContinue
}

Set-Content -Path $log -Value "Palco Livre - instalacao"
try {
    Install-Tool "uv" "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip" "uv.exe"
    Install-Tool "ffmpeg" "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.7z" "ffmpeg.exe"
    # Deno e necessario para o yt-dlp baixar do YouTube.
    Install-Tool "deno" "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip" "deno.exe"
    $uv = Join-Path $tools "uv\uv.exe"

    # O cache do uv fica na pasta do programa, e o Python e baixado por aqui (nao pelo uv):
    # o uv cria um link de pasta (junction) que o Windows recusa em alguns PCs (erro 448).
    $env:UV_CACHE_DIR = Join-Path $AppDir ".uv-cache"
    $env:UV_PYTHON_DOWNLOADS = "never"
    if (-not (Test-Path (Join-Path $AppDir "python\python\python.exe"))) {
        Say "Baixando o Python..."
        # Em variavel antes do pipe: o PowerShell 5.1 nao separa o array de ConvertFrom-Json.
        $pyList = (& $uv python list 3.12 --only-downloads --output-format json) -join "" | ConvertFrom-Json
        $pyUrl = ($pyList | Where-Object { $_.implementation -eq "cpython" -and $_.variant -eq "default" } |
            Select-Object -First 1).url
        if (-not $pyUrl) { throw "Nao encontrei o Python 3.12 para baixar." }
        $pyDir = Join-Path $AppDir "python"
        New-Item -ItemType Directory -Path $pyDir -Force | Out-Null
        $pyArchive = Join-Path $pyDir "python.tar.gz"
        & curl.exe -L --fail --silent --show-error --retry 20 --retry-all-errors --retry-delay 3 -C - -o $pyArchive $pyUrl
        if ($LASTEXITCODE -ne 0) { throw "Falha ao baixar o Python (verifique a internet)." }
        & tar.exe -xf $pyArchive -C $pyDir
        if ($LASTEXITCODE -ne 0) { throw "Falha ao extrair o Python." }
        Remove-Item $pyArchive -Force
    }
    $pythonExe = Join-Path $AppDir "python\python\python.exe"

    # uv escreve o progresso em stderr; com "Stop" isso viraria erro, entao
    # os comandos nativos rodam com "Continue" e so o codigo de saida decide.
    $ErrorActionPreference = "Continue"
    $venv = Join-Path $AppDir ".venv"
    # Reinstalando por cima (atualizacao): o ambiente ja existe, so se reinstalam as dependencias.
    if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
        Say "Criando o ambiente Python..."
        & $uv venv $venv --python $pythonExe --seed --clear 2>&1 | ForEach-Object { Add-Content -Path $log -Value ([string]$_) }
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
