$ErrorActionPreference = 'SilentlyContinue'
Write-Output ('UTC=' + (Get-Date).ToUniversalTime().ToString('o'))
Write-Output '--- python processes ---'
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Select-Object ProcessId,CommandLine,CreationDate |
  Format-List
Write-Output '--- cell task ---'
schtasks /query /tn '\QHCELL-Agent' /fo LIST /v
Write-Output '--- cell files ---'
Get-Item -LiteralPath 'D:\QHCELL\cell.py','D:\QHCELL\cell.log','D:\QHCELL\run_cell.ps1' -ErrorAction SilentlyContinue |
  Select-Object FullName,Length,LastWriteTime | Format-Table -AutoSize
Write-Output '--- cell log tail ---'
Get-Content -LiteralPath 'D:\QHCELL\cell.log' -Tail 80 -ErrorAction SilentlyContinue
Write-Output '--- watchdog source markers ---'
Select-String -LiteralPath 'D:\QHCELL\cell.py' -Pattern 'consecutive_bad','cooldown','RESTART','watchdog' -Context 1,1 -ErrorAction SilentlyContinue
