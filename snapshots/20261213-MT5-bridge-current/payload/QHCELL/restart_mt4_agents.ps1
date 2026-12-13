$ErrorActionPreference = 'Continue'
$key = '7af2221c27241dd524273d2752772aa43e6b18c0187dffbf'

function Stop-Port([int]$Port) {
    $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    foreach ($l in $listeners) { Stop-Process -Id $l.OwningProcess -Force -ErrorAction SilentlyContinue }
    $deadline = (Get-Date).AddSeconds(10)
    while ((Get-Date) -lt $deadline -and (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)) {
        Start-Sleep -Milliseconds 200
    }
}

function Start-PortableAgent([string]$Name, [int]$Port, [string]$Files, [string]$LogDir) {
    $env:API_KEY = $key
    $env:INSTANCE_NAME = "qhcell-$Name"
    $env:TERMINAL_FILES_DIR = $Files
    $env:SERVICE_PORT = [string]$Port
    $env:CMD_WAIT_SEC = '20'
    $env:SYNC_WAIT_SEC = '0.85'
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
    $out = Join-Path $LogDir 'agent.out.log'
    $err = Join-Path $LogDir 'agent.err.log'
    Start-Process -WindowStyle Hidden -FilePath 'D:\MT4LAB\agent\venv\Scripts\python.exe' `
        -WorkingDirectory 'D:\MT4LAB\agent' `
        -ArgumentList @('-m','uvicorn','main:app','--host','0.0.0.0','--port',[string]$Port,'--no-use-colors') `
        -RedirectStandardOutput $out -RedirectStandardError $err | Out-Null
}

# The two long-lived lab agents are task-managed; invoke their existing
# launcher after the listener is gone so credentials/file roots stay intact.
Stop-Port 8041
Stop-Port 8042
Start-ScheduledTask -TaskName 'MT4LAB-Agent-ic' -ErrorAction SilentlyContinue
Start-ScheduledTask -TaskName 'MT4LAB-Agent-exness' -ErrorAction SilentlyContinue

foreach ($s in @(
    @{ Name='m1'; Port=8065 }, @{ Name='m2'; Port=8066 },
    @{ Name='m3'; Port=8067 }, @{ Name='m4'; Port=8068 }
)) {
    Stop-Port $s.Port
    Start-PortableAgent $s.Name $s.Port `
        ("D:\QHCELL\pool\{0}\terminal\MQL4\Files\qhbridge" -f $s.Name) `
        ("D:\QHCELL\pool\{0}\logs" -f $s.Name)
}
Write-Output 'MT4 agents restart requested'
