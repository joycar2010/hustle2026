$ErrorActionPreference = 'Stop'
$stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMdd_HHmmss')
$backup = "D:\QHCELL\backups\cell_reload_$stamp"
New-Item -ItemType Directory -Path $backup -Force | Out-Null
Copy-Item -LiteralPath 'D:\QHCELL\cell.py','D:\QHCELL\run_cell.ps1' -Destination $backup -Force
Get-Process python -ErrorAction SilentlyContinue |
  Where-Object { $_.Path -like 'D:\QHMT5\runtime\releases\v1\venv-ic\Scripts\python.exe' } |
  ForEach-Object {
    $cmd = (Get-CimInstance Win32_Process -Filter "ProcessId=$($_.Id)").CommandLine
    if ($cmd -like '*cell:app*') { Stop-Process -Id $_.Id -Force }
  }
Start-Sleep -Seconds 2
schtasks /run /tn '\QHCELL-Agent' | Out-Null
Start-Sleep -Seconds 5
Write-Output ('backup=' + $backup)
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -like '*cell:app*' } |
  Select-Object ProcessId,CommandLine,CreationDate | Format-List
Get-Content -LiteralPath 'D:\QHCELL\logs\cell.out.log' -Tail 60 -ErrorAction SilentlyContinue
Get-Content -LiteralPath 'D:\QHCELL\logs\cell.err.log' -Tail 40 -ErrorAction SilentlyContinue
