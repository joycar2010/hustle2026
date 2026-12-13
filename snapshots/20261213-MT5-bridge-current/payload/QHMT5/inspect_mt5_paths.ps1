$ErrorActionPreference = 'SilentlyContinue'
foreach ($slot in 's1','s3') {
  Write-Output ('--- ' + $slot + ' ---')
  Get-Item -LiteralPath ("D:\QHMT5\runtime\pool\" + $slot), ("D:\QHMT5\runtime\pool\" + $slot + '\app'), ("D:\QHMT5\runtime\pool\" + $slot + '\.env') -Force | Select-Object FullName,LinkType,Target,Length,LastWriteTime | Format-List
  Get-FileHash -LiteralPath ("D:\QHMT5\runtime\releases\v1\ic\app\main.py") -Algorithm SHA256
}
Get-ChildItem -LiteralPath 'D:\QHMT5\runtime\pool\s1' -Force | Select-Object Name,Mode,Length,LastWriteTime
