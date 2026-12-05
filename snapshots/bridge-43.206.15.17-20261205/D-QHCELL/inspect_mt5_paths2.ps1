$ErrorActionPreference = 'SilentlyContinue'
foreach ($slot in 's1','s3') {
  Write-Output ('--- ' + $slot + ' ---')
  Get-ChildItem -LiteralPath ("D:\QHCELL\pool\" + $slot) -Force | Select-Object FullName,Mode,Length,LastWriteTime | Format-Table -AutoSize
  Get-ChildItem -LiteralPath ("D:\QHCELL\pool\" + $slot + '\inst') -Force | Select-Object FullName,Mode,Length,LastWriteTime | Format-Table -AutoSize
  Get-FileHash -LiteralPath ("D:\QHCELL\pool\" + $slot + '\inst\app\main.py') -Algorithm SHA256 -ErrorAction SilentlyContinue
  Get-Content -LiteralPath ("D:\QHCELL\pool\" + $slot + '\inst\.env') -ErrorAction SilentlyContinue
}
