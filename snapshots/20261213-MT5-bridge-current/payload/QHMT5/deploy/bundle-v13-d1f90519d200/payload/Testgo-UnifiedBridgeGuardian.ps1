Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$taskName = 'Testgo-MT5-Supervisor'
$supervisorPath = 'D:\QHMT5\supervisor.ps1'
$logPath = 'D:\QHMT5\logs\testgo-guardian.log'
try {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $logPath) | Out-Null
    $running = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
        Where-Object { [string]$_.CommandLine -match [regex]::Escape($supervisorPath) })
    if ($running.Count -eq 0) {
        Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') supervisor-down restart-request" -Encoding UTF8
        Start-ScheduledTask -TaskName $taskName
    }
} catch {
    try { Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') guardian-error=$($_.Exception.Message)" -Encoding UTF8 } catch {}
}
