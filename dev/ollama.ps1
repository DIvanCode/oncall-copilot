<#
Local Ollama server for On-call Copilot (standalone archive, no installer, no admin rights).

  powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 start
  powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 status
  powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 pull -Model qwen2.5:7b-instruct
  powershell -NoProfile -ExecutionPolicy Bypass -File dev\ollama.ps1 stop

The server listens on 127.0.0.1:11434 only and is never exposed to the network.
OLLAMA_HOME points to the folder that contains bin\ollama.exe (default D:\ollama).
Models are stored in OLLAMA_HOME\models.
#>
param(
    [Parameter(Mandatory = $true)][ValidateSet('start', 'stop', 'status', 'pull')][string]$Command,
    [string]$Model = 'qwen2.5:7b-instruct'
)
$ErrorActionPreference = 'Stop'

$ollamaHome = if ($env:OLLAMA_HOME) { $env:OLLAMA_HOME } else { 'D:\ollama' }
$exe = Join-Path $ollamaHome 'bin\ollama.exe'
$logs = Join-Path $ollamaHome 'logs'
$baseUrl = 'http://127.0.0.1:11434'

# Loopback only, models off the system drive, one request at a time.
$env:OLLAMA_HOST = '127.0.0.1:11434'
$env:OLLAMA_MODELS = Join-Path $ollamaHome 'models'
$env:OLLAMA_NUM_PARALLEL = '1'

function Test-Ollama {
    try { Invoke-RestMethod -Uri "$baseUrl/api/version" -TimeoutSec 3 | Out-Null; return $true }
    catch { return $false }
}

switch ($Command) {
    'start' {
        if (Test-Ollama) { Write-Host "Ollama is already running at $baseUrl"; break }
        if (-not (Test-Path $exe)) { throw "Not found: $exe. Set OLLAMA_HOME to the folder with bin\ollama.exe" }
        New-Item -ItemType Directory -Force -Path $logs, $env:OLLAMA_MODELS | Out-Null
        # cmd does the redirection and Start-Process opens a separate hidden console, so the server
        # is fully detached from the caller even when the script runs from a pipe.
        $outLog = Join-Path $logs 'serve.out.log'
        $errLog = Join-Path $logs 'serve.err.log'
        $cmdLine = "/c `"`"$exe`" serve 1>`"$outLog`" 2>`"$errLog`"`""
        Start-Process -FilePath $env:ComSpec -ArgumentList $cmdLine -WindowStyle Hidden
        for ($i = 0; $i -lt 30 -and -not (Test-Ollama); $i++) { Start-Sleep -Seconds 1 }
        if (-not (Test-Ollama)) { throw "Ollama did not answer within 30 s. See $logs\serve.err.log" }
        Write-Host "Ollama started at $baseUrl (loopback only), models: $env:OLLAMA_MODELS"
    }
    'stop' {
        Get-Process -Name 'ollama*' -ErrorAction SilentlyContinue | Stop-Process -Force
        Write-Host 'Ollama stopped'
    }
    'status' {
        if (-not (Test-Ollama)) { Write-Host "Ollama is not running at $baseUrl"; exit 1 }
        $version = (Invoke-RestMethod -Uri "$baseUrl/api/version").version
        Write-Host "Ollama $version at $baseUrl, models: $env:OLLAMA_MODELS"
        $addresses = Get-NetTCPConnection -LocalPort 11434 -State Listen -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty LocalAddress -Unique
        Write-Host "Listening on: $($addresses -join ', ')"
        $loaded = Invoke-RestMethod -Uri "$baseUrl/api/ps"
        if ($loaded.models) {
            foreach ($item in $loaded.models) {
                Write-Host ("  loaded: {0}  VRAM {1:N0} MB" -f $item.name, ($item.size_vram / 1MB))
            }
        } else {
            Write-Host '  no models loaded in memory'
        }
        $freeGb = [math]::Round((Get-Item $env:OLLAMA_MODELS).PSDrive.Free / 1GB, 1)
        Write-Host "Free space on the models drive: $freeGb GB"
    }
    'pull' {
        $freeGb = [math]::Round((Get-Item (Split-Path $env:OLLAMA_MODELS -Parent)).PSDrive.Free / 1GB, 1)
        Write-Host "Free space before pull: $freeGb GB"
        & $exe pull $Model
    }
}
