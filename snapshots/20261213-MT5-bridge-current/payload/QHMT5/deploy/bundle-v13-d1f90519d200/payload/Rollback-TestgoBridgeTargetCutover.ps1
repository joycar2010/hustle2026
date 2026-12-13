[CmdletBinding()]
param(
    [string]$StatePath = 'D:\QHMT5\control\active-cutover.json',
    [switch]$BackendStillOldRouteVerified,
    [switch]$Rollback
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if (-not $Rollback -or -not $BackendStillOldRouteVerified) {
    throw 'Refusing rollback without both confirmation switches'
}

$root = 'D:\QHMT5'
$agentRoot = 'C:\MT5Agent'
$expectedIp = '172.31.5.62'
$expectedComputer = 'EC2AMAZ-2SH9D10'
$expectedInstanceId = 'i-042fed5ae49481f3a'
$allNames = @('by01','by02','by03','ic01','ic02','ic03','ic02-0','ic03-0','bysys','icsysnew','icsys')
$ports = @(8001,8002,8003,8021,8022,8023,8024,8025,8886,8887,8888)
$payloadNames = @('by02','by03','ic02','ic03','ic02-0','ic03-0','bysys','icsysnew')
$newNames = @('by02','by03','ic02','ic03','ic02-0','ic03-0')
$legacyQhTasks = @(
    'MT4LAB-Agent-exness','MT4LAB-Agent-ic','MT4LAB-Startup','QH-MT4-Agent-Watchdog',
    'QHCELL-Agent','QHCELL-t-m1','QHCELL-t-m2','QHCELL-t-m3','QHCELL-t-m4',
    'QHMT5-Guardian','QHMT5-Launch-Interactive','QHMT5-LaunchBridges'
)
$rollbackTasks = @('MT5Agent-NewBridge') + $legacyQhTasks
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-Utf8NoBom([string]$Path, [string]$Content) {
    [System.IO.File]::WriteAllText($Path, ($Content.TrimEnd("`r", "`n") + [Environment]::NewLine), $utf8NoBom)
}

function Stop-TargetAgent([int]$TimeoutSeconds=30) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        Disable-ScheduledTask -TaskName 'MT5Agent-NewBridge' -ErrorAction SilentlyContinue | Out-Null
        Stop-ScheduledTask -TaskName 'MT5Agent-NewBridge' -ErrorAction SilentlyContinue
        $agentProcesses = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            [string]$_.Name -match '^(?i)pythonw?\.exe$' -and
            [string]$_.CommandLine -match '(?i)C:\\MT5Agent\\main_v3\.py(?:\s|$)'
        })
        foreach ($process in $agentProcesses) {
            Stop-Process -Id ([int]$process.ProcessId) -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Milliseconds 500
        $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object {
            [int]$_.LocalPort -eq 8765
        })
        if ($listeners.Count -eq 0) { return }
        $agentPids = @($agentProcesses | ForEach-Object { [int]$_.ProcessId })
        $foreign = @($listeners | Where-Object { [int]$_.OwningProcess -notin $agentPids })
        if ($foreign.Count -gt 0) {
            $owners = @($foreign | ForEach-Object { [int]$_.OwningProcess }) -join ','
            throw "Refusing to stop unexpected owner on Agent port 8765: $owners"
        }
    } while ((Get-Date) -lt $deadline)
    throw 'Target Agent did not stop during rollback fencing'
}

function Get-InstanceId {
    $token = Invoke-RestMethod -Method Put -Uri 'http://169.254.169.254/latest/api/token' `
        -Headers @{'X-aws-ec2-metadata-token-ttl-seconds'='60'} -TimeoutSec 3
    Invoke-RestMethod -Uri 'http://169.254.169.254/latest/meta-data/instance-id' `
        -Headers @{'X-aws-ec2-metadata-token'=$token} -TimeoutSec 3
}

function Read-Env([string]$Path) {
    $values = [ordered]@{}
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        if ($line -match '^\s*([^#=]+?)\s*=(.*)$') {
            $values[$Matches[1].Trim()] = $Matches[2].Trim().Trim('"').Trim("'")
        }
    }
    return $values
}

$ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Select-Object -ExpandProperty IPAddress)
if ($expectedIp -notin $ips -or $env:COMPUTERNAME -ne $expectedComputer -or (Get-InstanceId) -ne $expectedInstanceId) {
    throw 'Refusing rollback: target identity mismatch'
}
if (-not (Test-Path -LiteralPath $StatePath -PathType Leaf)) { throw "Cutover state missing: $StatePath" }
$state = Get-Content -LiteralPath $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json
if ([string]$state.status -eq 'rolled_back_target_fenced') {
    [ordered]@{status='already_rolled_back_target_fenced';backup_root=[string]$state.backup_root} | ConvertTo-Json -Compress
    exit 0
}
if ([string]$state.status -notin @('activating','target_activation_failed_fenced','target_active_backend_not_switched')) {
    throw "Refusing rollback from target state: $($state.status)"
}
$backupRoot = [string]$state.backup_root
if (-not (Test-Path -LiteralPath $backupRoot -PathType Container)) { throw "Rollback backup missing: $backupRoot" }

foreach ($name in $allNames) {
    Set-Content -LiteralPath (Join-Path $root "holds\$name.hold") -Value 'rollback hold' -Encoding ASCII
}
Disable-ScheduledTask -TaskName 'Testgo-MT5-Guardian' -ErrorAction SilentlyContinue | Out-Null
Disable-ScheduledTask -TaskName 'Testgo-MT5-Supervisor' -ErrorAction SilentlyContinue | Out-Null
Stop-ScheduledTask -TaskName 'Testgo-MT5-Supervisor' -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
    Where-Object { [string]$_.CommandLine -match '(?i)D:\\QHMT5\\supervisor\.ps1' } |
    ForEach-Object { Stop-Process -Id ([int]$_.ProcessId) -Force -ErrorAction SilentlyContinue }
foreach ($port in $ports) {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { [string]$_.CommandLine -match ('(?i)--port\s+' + $port + '(?:\s|$)') } |
        ForEach-Object { Stop-Process -Id ([int]$_.ProcessId) -Force -ErrorAction SilentlyContinue }
}
foreach ($name in $allNames) {
    $terminalExe = Join-Path $root "terminals\$name\terminal64.exe"
    Get-CimInstance Win32_Process -Filter "Name='terminal64.exe'" -ErrorAction SilentlyContinue |
        Where-Object { [string]$_.ExecutablePath -eq $terminalExe } |
        ForEach-Object { Stop-Process -Id ([int]$_.ProcessId) -Force -ErrorAction SilentlyContinue }
}

Stop-TargetAgent

$failedRoot = Join-Path $backupRoot ("failed-target-{0}" -f (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ'))
New-Item -ItemType Directory -Force -Path (Join-Path $failedRoot 'instances'), (Join-Path $failedRoot 'terminals') | Out-Null
foreach ($name in $payloadNames) {
    $live = Join-Path $root "instances\$name"
    if (Test-Path -LiteralPath $live) { Move-Item -LiteralPath $live -Destination (Join-Path $failedRoot "instances\$name") }
}
foreach ($name in @('bysys','icsysnew')) {
    $saved = Join-Path $backupRoot "replaced-instances\$name"
    if (-not (Test-Path -LiteralPath $saved -PathType Container)) { throw "Replaced instance backup missing: $name" }
    Move-Item -LiteralPath $saved -Destination (Join-Path $root "instances\$name")
}
foreach ($name in @('by01','ic01','icsys')) {
    $live = Join-Path $root "instances\$name"
    if (Test-Path -LiteralPath $live) { Move-Item -LiteralPath $live -Destination (Join-Path $failedRoot "instances\$name") }
    Copy-Item -LiteralPath (Join-Path $backupRoot "preserved-instances\$name") -Destination $live -Recurse
}
foreach ($name in $newNames) {
    $terminal = Join-Path $root "terminals\$name"
    if (Test-Path -LiteralPath $terminal) { Move-Item -LiteralPath $terminal -Destination (Join-Path $failedRoot "terminals\$name") }
}

foreach ($path in @('supervisor.ps1','guardian.ps1','launch_bridges.ps1')) {
    $saved = Join-Path $backupRoot $path
    if (Test-Path -LiteralPath $saved -PathType Leaf) { Copy-Item -LiteralPath $saved -Destination (Join-Path $root $path) -Force }
}
foreach ($path in @('config.json','instances.json','bridge_ports.json','main_v3.py')) {
    $saved = Join-Path $backupRoot "agent-$path"
    if (Test-Path -LiteralPath $saved -PathType Leaf) { Copy-Item -LiteralPath $saved -Destination (Join-Path $agentRoot $path) -Force }
}

Unregister-ScheduledTask -TaskName 'Testgo-MT5-Guardian' -Confirm:$false -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName 'Testgo-MT5-Supervisor' -Confirm:$false -ErrorAction SilentlyContinue
foreach ($taskName in $rollbackTasks) {
    # Retired Go/QH ownership must remain fail-closed. Restoring S4U task XML
    # can require credentials and would also recreate an unwanted start path.
    Disable-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Out-Null
    Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
}
Get-NetFirewallRule -DisplayName 'Testgo bridge from backend' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
foreach ($name in $allNames) {
    Set-Content -LiteralPath (Join-Path $root "holds\$name.hold") -Value 'target rollback fenced' -Encoding ASCII
}
Start-Sleep -Seconds 2
$remaining = @(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object {
    $_.LocalPort -in @($ports + @(8041,8042,8061,8062,8063,8064,8065,8066,8067,8068,8600,8765))
})
if ($remaining.Count -ne 0) { throw 'Target rollback fence verification failed' }

$state.status = 'rolled_back_target_fenced'
$state | Add-Member -MemberType NoteProperty -Name rolled_back_utc `
    -Value (Get-Date).ToUniversalTime().ToString('o') -Force
$state | Add-Member -MemberType NoteProperty -Name failed_target_saved_at -Value $failedRoot -Force
Write-Utf8NoBom -Path $StatePath -Content ($state | ConvertTo-Json -Depth 8)
[ordered]@{status='rolled_back_target_fenced';backup_root=$backupRoot;failed_target_saved_at=$failedRoot;listeners=0} | ConvertTo-Json -Compress
