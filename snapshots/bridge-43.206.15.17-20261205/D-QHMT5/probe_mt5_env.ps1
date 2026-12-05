$ErrorActionPreference = 'SilentlyContinue'
foreach ($slot in 's1','s3') {
  Write-Output ('--- ' + $slot + ' env ---')
  Get-Content -LiteralPath ("D:\QHMT5\runtime\pool\" + $slot + "\instance.env") -ErrorAction SilentlyContinue
  Get-Content -LiteralPath ("D:\QHMT5\runtime\pool\" + $slot + "\.env") -ErrorAction SilentlyContinue
}
Write-Output '--- process env keys ---'
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -like '*--port 8061*' -or $_.CommandLine -like '*--port 8063*' } |
  Select-Object ProcessId,CommandLine
