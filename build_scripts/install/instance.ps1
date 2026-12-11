# Palco Livre: garante uma unica instancia saudavel (usado por launch.ps1 e iniciar_palcolivre.ps1).
#
# Instancia saudavel = servidor respondendo E janela do programa aberta na tela.
# Saudavel: nao mexe em nada. Com qualquer defeito (servidor sem janela, janela sem servidor,
# servidor travado, processos residuais): encerra tudo do programa para abrir do zero.

function Get-ProgramBrowsers([string]$DataDir) {
    $profile = (Join-Path $DataDir "browser_profile").ToLower()
    Get-CimInstance Win32_Process -Filter "Name='chrome.exe' OR Name='msedge.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.ToLower().Contains($profile) }
}

function Test-ServerResponds([int]$Port) {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/splash" -UseBasicParsing -TimeoutSec 4
        return $r.StatusCode -eq 200
    } catch { return $false }
}

function Test-WindowOpen($Browsers) {
    # Processo principal do navegador (sem --type=) com janela visivel na barra de tarefas.
    foreach ($b in $Browsers | Where-Object { $_.CommandLine -notmatch '--type=' }) {
        $p = Get-Process -Id $b.ProcessId -ErrorAction SilentlyContinue
        if ($p -and $p.MainWindowHandle -ne 0) { return $true }
    }
    return $false
}

function Stop-ProgramProcesses([string]$Root, [string]$DataDir, [int]$Port) {
    $ids = @()
    $ids += Get-ProgramBrowsers $DataDir | ForEach-Object { $_.ProcessId }
    $ids += Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        ForEach-Object { $_.OwningProcess }
    $rootLower = $Root.ToLower()
    $ids += Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='pikaraoke.exe'" |
        Where-Object {
            $_.CommandLine -and $_.CommandLine.ToLower().Contains($rootLower) -and
            $_.CommandLine -match 'pikaraoke\.(exe|app|cli)'
        } | ForEach-Object { $_.ProcessId }
    foreach ($id in ($ids | Where-Object { $_ -and $_ -ne $PID } | Sort-Object -Unique)) {
        & taskkill /PID $id /T /F 2>$null | Out-Null
    }
    Start-Sleep -Milliseconds 1000
}

# Retorna $true se ja existe uma instancia saudavel (o chamador deve sair sem abrir outra).
function Invoke-SingleInstance([string]$Root, [string]$DataDir, [int]$Port = 5555) {
    $browsers = @(Get-ProgramBrowsers $DataDir)
    $listening = [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    if ($listening -and (Test-ServerResponds $Port) -and (Test-WindowOpen $browsers)) { return $true }
    Stop-ProgramProcesses $Root $DataDir $Port
    return $false
}
