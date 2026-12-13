$ErrorActionPreference = 'Continue'
& schtasks.exe /end /tn 'QHCELL-t-m2' 2>$null
Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -eq 'python.exe' -and $_.CommandLine -like '*--port 8066*') -or
    ($_.Name -eq 'terminal.exe' -and $_.CommandLine -like '*pool\m2\terminal*')
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 3
& schtasks.exe /run /tn 'QHCELL-t-m2' | Out-Null
Start-Sleep -Seconds 2
$env:API_KEY = '7af2221c27241dd524273d2752772aa43e6b18c0187dffbf'
$env:INSTANCE_NAME = 'qhcell-m2'
$env:TERMINAL_FILES_DIR = 'D:\QHCELL\pool\m2\terminal\MQL4\Files\qhbridge'
$env:SERVICE_PORT = '8066'
$env:CMD_WAIT_SEC = '20'
$env:SYNC_WAIT_SEC = '0.85'
$log = 'D:\QHCELL\pool\m2\logs\agent.out.log'
$err = 'D:\QHCELL\pool\m2\logs\agent.err.log'
Start-Process -WindowStyle Hidden -FilePath 'D:\MT4LAB\agent\venv\Scripts\python.exe' `
    -WorkingDirectory 'D:\MT4LAB\agent' `
    -ArgumentList @('-m','uvicorn','main:app','--host','0.0.0.0','--port','8066','--no-use-colors') `
    -RedirectStandardOutput $log -RedirectStandardError $err
Write-Output 'm2 restart requested'
