[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)]
    [string]$StageRoot,
    [Parameter(Mandatory=$true)]
    [string]$SourceFencePath,
    [switch]$Activate
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

if (-not $Activate) { throw 'Refusing target cutover without -Activate' }

$root = 'D:\QHMT5'
$agentRoot = 'C:\MT5Agent'
$expectedTarget = [ordered]@{private_ip='172.31.5.62';computer='EC2AMAZ-2SH9D10';instance_id='i-042fed5ae49481f3a'}
$instances = @(
    [ordered]@{name='by01';     family='bybit'; port=8001; login='2163899';  server='Bybit-Live-3';       symbol='XAUUSD+'; active=$false},
    [ordered]@{name='by02';     family='bybit'; port=8002; login='6380983';  server='Bybit-Live-2';       symbol='XAUUSD+'; active=$true },
    [ordered]@{name='by03';     family='bybit'; port=8003; login='3971962';  server='Bybit-Live-2';       symbol='XAUUSD+'; active=$true },
    [ordered]@{name='ic01';     family='ic';    port=8021; login='15016910'; server='ICMarketsSC-MT5-6'; symbol='XAUUSD';  active=$false},
    [ordered]@{name='ic02';     family='ic';    port=8022; login='15021108'; server='ICMarketsSC-MT5-6'; symbol='XAUUSD';  active=$true },
    [ordered]@{name='ic03';     family='ic';    port=8023; login='15022679'; server='ICMarketsSC-MT5-6'; symbol='XAUUSD';  active=$true },
    [ordered]@{name='ic02-0';   family='ic';    port=8024; login='15017157'; server='ICMarketsSC-MT5-6'; symbol='XAUUSD';  active=$true },
    [ordered]@{name='ic03-0';   family='ic';    port=8025; login='15018228'; server='ICMarketsSC-MT5-6'; symbol='XAUUSD';  active=$true },
    [ordered]@{name='bysys';    family='bybit'; port=8886; login='2325036';  server='Bybit-Live-2';       symbol='XAUUSD+'; active=$true },
    [ordered]@{name='icsysnew'; family='ic';    port=8887; login='15018846'; server='ICMarketsSC-MT5-6'; symbol='XAUUSD';  active=$true },
    [ordered]@{name='icsys';    family='ic';    port=8888; login='15015331'; server='ICMarketsSC-MT5-6'; symbol='XAUUSD';  active=$false}
)
$activeNames = @($instances | Where-Object active | ForEach-Object name)
$disabledNames = @($instances | Where-Object { -not $_.active } | ForEach-Object name)
$payloadNames = @('by02','by03','ic02','ic03','ic02-0','ic03-0','bysys','icsysnew')
$newNames = @('by02','by03','ic02','ic03','ic02-0','ic03-0')
$legacyQhPorts = @(8041,8042,8061,8062,8063,8064,8065,8066,8067,8068,8600)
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

function Assert-NoUtf8Bom([string]$Path) {
    $bytes = [System.IO.File]::ReadAllBytes($Path)
    if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
        throw "UTF-8 BOM is forbidden: $Path"
    }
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

function Write-Env([System.Collections.IDictionary]$Values, [string]$Path) {
    $lines = foreach ($key in $Values.Keys) { "{0}={1}" -f $key, $Values[$key] }
    Write-Utf8NoBom -Path $Path -Content ($lines -join [Environment]::NewLine)
}

function New-RandomHex([int]$Bytes=32) {
    $buffer = New-Object byte[] $Bytes
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($buffer) } finally { $rng.Dispose() }
    return -join ($buffer | ForEach-Object { $_.ToString('x2') })
}

function Get-PositionFingerprint($Response) {
    $rows = @()
    if ($null -ne $Response -and $null -ne $Response.positions) {
        $rows = @($Response.positions | ForEach-Object {
            [ordered]@{
                ticket=[string]$_.ticket
                symbol=[string]$_.symbol
                type=[string]$_.type
                volume=[string]$_.volume
                price_open=[string]$_.price_open
                sl=[string]$_.sl
                tp=[string]$_.tp
            }
        } | Sort-Object ticket)
    }
    $json = $rows | ConvertTo-Json -Depth 5 -Compress
    if ($null -eq $json) { $json = '[]' }
    $bytes = [Text.Encoding]::UTF8.GetBytes($json)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $hash = $sha.ComputeHash($bytes) } finally { $sha.Dispose() }
    return [ordered]@{count=$rows.Count;sha256=(-join ($hash | ForEach-Object {$_.ToString('X2')}))}
}

function Stop-ExactPort([int]$Port) {
    $processes = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { [string]$_.CommandLine -match ('(?i)--port\s+' + $Port + '(?:\s|$)') })
    $processIds = @($processes | ForEach-Object { [int]$_.ProcessId })
    $foreign = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
        Where-Object { [int]$_.OwningProcess -notin $processIds })
    if ($foreign.Count -gt 0) { throw "Refusing to stop unexpected owner on port $Port" }
    foreach ($process in $processes) {
        Stop-Process -Id ([int]$process.ProcessId) -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 300
    if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
        throw "Port did not stop: $Port"
    }
}

function Stop-ManagedTarget {
    Disable-ScheduledTask -TaskName 'Testgo-MT5-Guardian' -ErrorAction SilentlyContinue | Out-Null
    Disable-ScheduledTask -TaskName 'Testgo-MT5-Supervisor' -ErrorAction SilentlyContinue | Out-Null
    Stop-ScheduledTask -TaskName 'Testgo-MT5-Supervisor' -ErrorAction SilentlyContinue
    foreach ($instance in $instances) {
        Stop-ExactPort $instance.port
        $terminalExe = Join-Path $root ("terminals\{0}\terminal64.exe" -f $instance.name)
        Get-CimInstance Win32_Process -Filter "Name='terminal64.exe'" -ErrorAction SilentlyContinue |
            Where-Object { [string]$_.ExecutablePath -eq $terminalExe } |
            ForEach-Object { Stop-Process -Id ([int]$_.ProcessId) -Force -ErrorAction SilentlyContinue }
    }
    Stop-TargetAgent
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
    throw 'Target Agent did not stop during fencing'
}

function Stop-LegacyQhRuntime {
    foreach ($taskName in $legacyQhTasks) {
        Disable-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Out-Null
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    }
    $legacyProcesses = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $command = [string]$_.CommandLine
        $executable = [string]$_.ExecutablePath
        $command -match '(?i)D:\\(QHCELL|MT4LAB)\\' -or $executable -match '(?i)^D:\\(QHCELL|MT4LAB)\\' -or
        @($legacyQhPorts | Where-Object { $command -match ('(?i)--port\s+' + $_ + '(?:\s|$)') }).Count -gt 0
    })
    foreach ($process in $legacyProcesses) {
        Stop-Process -Id ([int]$process.ProcessId) -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 2
    $remainingListeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalPort -in $legacyQhPorts })
    $remainingProcesses = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $command = [string]$_.CommandLine
        $executable = [string]$_.ExecutablePath
        $command -match '(?i)D:\\(QHCELL|MT4LAB)\\' -or $executable -match '(?i)^D:\\(QHCELL|MT4LAB)\\' -or
        @($legacyQhPorts | Where-Object { $command -match ('(?i)--port\s+' + $_ + '(?:\s|$)') }).Count -gt 0
    })
    $enabledTasks = @(Get-ScheduledTask -ErrorAction SilentlyContinue |
        Where-Object { $_.TaskName -in $legacyQhTasks -and $_.Settings.Enabled })
    if ($remainingListeners.Count -ne 0 -or $remainingProcesses.Count -ne 0 -or $enabledTasks.Count -ne 0) {
        throw 'Legacy QH runtime fencing failed'
    }
}

function Wait-TargetHealth([int]$TimeoutSeconds=240) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $last = @()
    do {
        $last = @()
        foreach ($instance in $instances | Where-Object active) {
            $envValues = Read-Env (Join-Path $root ("instances\{0}\.env" -f $instance.name))
            try {
                $headers = @{'X-API-Key'=[string]$envValues.API_KEY}
                $health = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/health" -f $instance.port) -TimeoutSec 4
                $account = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/mt5/account/info" -f $instance.port) -Headers $headers -TimeoutSec 4
                $tick = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/mt5/tick/{1}" -f $instance.port, [uri]::EscapeDataString($instance.symbol)) -Headers $headers -TimeoutSec 4
                $reportedLogin = if ($account.login) { [string]$account.login } else { [string]$account.account }
                $tickAgeMs = [math]::Abs([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() - [int64]$tick.time_msc)
                $ok = ($health.mt5 -eq $true -and $reportedLogin -eq $instance.login -and
                    [string]$account.server -eq $instance.server -and [double]$tick.bid -gt 0 -and
                    [double]$tick.ask -ge [double]$tick.bid -and $tickAgeMs -le 30000)
            } catch { $ok = $false }
            $last += [ordered]@{name=$instance.name;port=$instance.port;healthy=$ok}
        }
        if (@($last | Where-Object { -not $_.healthy }).Count -eq 0) { return $last }
        Start-Sleep -Seconds 5
    } while ((Get-Date) -lt $deadline)
    throw ('Target health timeout: ' + (($last | Where-Object { -not $_.healthy } | ForEach-Object name) -join ','))
}

function Assert-AgentHealth([string]$ApiKey) {
    $agent = Invoke-RestMethod -Uri 'http://127.0.0.1:8765/health' `
        -Headers @{'X-API-Key'=$ApiKey} -TimeoutSec 8
    $expectedPorts = @($instances | Where-Object active | ForEach-Object port | Sort-Object)
    $actualPorts = @($agent.bridges.listening_ports | ForEach-Object { [int]$_ } | Sort-Object)
    if ([string]$agent.status -ne 'ok' -or [string]$agent.agent -ne 'MT5 Windows Agent V3' -or
        [string]$agent.version -ne '3.0.0' -or [int]$agent.instances.total -ne 11 -or
        [int]$agent.instances.running -ne 8 -or [int]$agent.bridges.total -ne 8 -or
        [int]$agent.bridges.alive -ne 8 -or [int]$agent.bridges.running -ne 8 -or
        (Compare-Object $expectedPorts $actualPorts)) {
        throw 'Target Agent identity or 8/8 runtime health mismatch'
    }
}

function Assert-BackendConnectionsFenced {
    $watchedPorts = @(8001,8002,8003,8021,8022,8023,8024,8025,8765,8886,8887,8888)
    foreach ($sample in 1..3) {
        $forbidden = @(Get-NetTCPConnection -ErrorAction SilentlyContinue | Where-Object {
            $_.LocalPort -in $watchedPorts -and $_.RemoteAddress -in @(
                '172.31.2.22', '172.31.36.34', '172.31.36.241'
            )
        })
        if ($forbidden.Count -ne 0) {
            throw 'Go/QH backend connection remains on the unified Test bridge'
        }
        if ($sample -lt 3) { Start-Sleep -Seconds 2 }
    }
}

$ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Select-Object -ExpandProperty IPAddress)
if ($expectedTarget.private_ip -notin $ips -or $env:COMPUTERNAME -ne $expectedTarget.computer -or
    (Get-InstanceId) -ne $expectedTarget.instance_id) {
    throw 'Refusing cutover: target identity mismatch'
}

$stagePath = Join-Path $StageRoot 'stage.json'
$manifestPath = Join-Path $StageRoot 'manifest.json'
$preparedInstances = Join-Path $StageRoot 'prepared\instances'
$preparedTerminals = Join-Path $StageRoot 'prepared\terminals'
foreach ($required in @($stagePath,$manifestPath,$SourceFencePath)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "Required control file missing: $required" }
}
$stage = Get-Content -LiteralPath $stagePath -Raw -Encoding UTF8 | ConvertFrom-Json
$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
$sourceFence = Get-Content -LiteralPath $SourceFencePath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($stage.status -ne 'prepared_not_active' -or [int]$manifest.schema_version -ne 2) { throw 'Stage state invalid' }
$actualManifestHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $manifestPath).Hash
if ([string]$stage.bundle_manifest_sha256 -ne $actualManifestHash) { throw 'Stage manifest hash mismatch' }
if (@($manifest.allow_unavailable_instances).Count -ne 0) { throw 'Unavailable-instance exception is forbidden' }
if ([string]$sourceFence.source_instance_id -ne 'i-0b298c84b03248a52' -or
    [string]$sourceFence.source_computer -ne 'EC2AMAZ-31MJ3VQ' -or
    [string]$sourceFence.source_public_ip -ne '52.198.141.133' -or
    [string]$sourceFence.source_private_ip -ne '172.31.14.113' -or
    -not [bool]$sourceFence.fenced -or [int]$sourceFence.listeners_remaining -ne 0 -or
    [int]$sourceFence.bridge_processes_remaining -ne 0 -or
    -not [bool]$sourceFence.agent_stopped -or -not [bool]$sourceFence.autostart_disabled -or
    -not [bool]$sourceFence.disabled_ports_stopped) {
    throw 'Source fencing proof invalid'
}
if (@($sourceFence.instances).Count -ne 8 -or
    @($sourceFence.instances | Where-Object {
        -not [bool]$_.healthy -or [string]$_.reported_login -ne [string]$_.login -or
        [string]$_.reported_server -ne [string]$_.server
    }).Count -ne 0) {
    throw 'Source identity/health baseline invalid'
}
$manifestPositionTotal = [int](($manifest.instances | Measure-Object -Property positions -Sum).Sum)
$fencePositionTotal = [int](($sourceFence.instances | Measure-Object -Property position_count -Sum).Sum)
if ($manifestPositionTotal -ne $fencePositionTotal -or
    [int]$sourceFence.expected_total_positions -ne $manifestPositionTotal) {
    throw 'Manifest and source-fence position totals do not match'
}
foreach ($manifestRow in $manifest.instances) {
    $fenceRow = @($sourceFence.instances | Where-Object { $_.name -eq $manifestRow.name })
    if ($fenceRow.Count -ne 1 -or [int]$fenceRow[0].position_count -ne [int]$manifestRow.positions -or
        [string]$fenceRow[0].position_sha256 -ne [string]$manifestRow.position_sha256) {
        throw "Source positions changed after bundle creation: $($manifestRow.name)"
    }
}
$fenceAge = (Get-Date).ToUniversalTime() - [datetime]::Parse([string]$sourceFence.fenced_utc).ToUniversalTime()
if ($fenceAge.TotalMinutes -lt 0 -or $fenceAge.TotalMinutes -gt 45) { throw 'Source fencing proof expired' }

foreach ($name in $payloadNames) {
    if (-not (Test-Path -LiteralPath (Join-Path $preparedInstances "$name\app\main.py") -PathType Leaf)) {
        throw "Prepared instance missing: $name"
    }
}
foreach ($name in $newNames) {
    if (-not (Test-Path -LiteralPath (Join-Path $preparedTerminals "$name\terminal64.exe") -PathType Leaf)) {
        throw "Prepared terminal missing: $name"
    }
}
if (@($stage.prepared_instances).Count -ne 8) { throw 'Prepared hash manifest count mismatch' }
foreach ($row in $stage.prepared_instances) {
    $name = [string]$row.name
    $instanceDir = Join-Path $preparedInstances $name
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $instanceDir 'app\main.py')).Hash -ne [string]$row.main_sha256 -or
        (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $instanceDir '.env')).Hash -ne [string]$row.env_sha256) {
        throw "Prepared instance hash mismatch: $name"
    }
    $stateDb = Join-Path $instanceDir 'state\idempotency.db'
    if ([string]$row.idempotency_sha256 -and
        (Get-FileHash -Algorithm SHA256 -LiteralPath $stateDb).Hash -ne [string]$row.idempotency_sha256) {
        throw "Prepared idempotency hash mismatch: $name"
    }
    if ([string]$row.terminal_sha256) {
        $terminalExe = Join-Path $preparedTerminals "$name\terminal64.exe"
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $terminalExe).Hash -ne [string]$row.terminal_sha256) {
            throw "Prepared terminal hash mismatch: $name"
        }
    }
}
foreach ($row in $stage.control_scripts) {
    $scriptPath = Join-Path $StageRoot ("control\{0}" -f [string]$row.name)
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $scriptPath).Hash -ne [string]$row.sha256) {
        throw "Prepared control hash mismatch: $($row.name)"
    }
}
if (Get-NetFirewallRule -DisplayName 'Testgo bridge from backend' -ErrorAction SilentlyContinue) {
    throw 'Pre-existing Test backend firewall allow rule is forbidden'
}

$backupRoot = Join-Path $root ("backups\testgo-cutover-{0}" -f (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ'))
New-Item -ItemType Directory -Force -Path $backupRoot | Out-Null
& icacls.exe $backupRoot /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' | Out-Null
foreach ($path in @('supervisor.ps1','guardian.ps1','launch_bridges.ps1')) {
    $source = Join-Path $root $path
    if (Test-Path -LiteralPath $source -PathType Leaf) { Copy-Item -LiteralPath $source -Destination $backupRoot }
}
foreach ($path in @('config.json','instances.json','bridge_ports.json','main_v3.py')) {
    $source = Join-Path $agentRoot $path
    if (Test-Path -LiteralPath $source -PathType Leaf) { Copy-Item -LiteralPath $source -Destination (Join-Path $backupRoot "agent-$path") }
}
$preservedRoot = Join-Path $backupRoot 'preserved-instances'
New-Item -ItemType Directory -Force -Path $preservedRoot | Out-Null
foreach ($name in @('by01','ic01','icsys')) {
    Copy-Item -LiteralPath (Join-Path $root "instances\$name") -Destination (Join-Path $preservedRoot $name) -Recurse
}
if (Test-Path -LiteralPath (Join-Path $root 'control') -PathType Container) {
    Copy-Item -LiteralPath (Join-Path $root 'control') -Destination (Join-Path $backupRoot 'previous-control') -Recurse
}
foreach ($taskName in $rollbackTasks) {
    $xml = Export-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($xml) { Set-Content -LiteralPath (Join-Path $backupRoot ("task-{0}.xml" -f $taskName)) -Value $xml -Encoding Unicode }
}

$cutoverState = [ordered]@{
    schema_version=1
    started_utc=(Get-Date).ToUniversalTime().ToString('o')
    stage_root=$StageRoot
    source_fence=$SourceFencePath
    backup_root=$backupRoot
    pre_hold_names=@(Get-ChildItem (Join-Path $root 'holds') -File -Filter '*.hold' -ErrorAction SilentlyContinue |
        ForEach-Object { $_.BaseName } | Sort-Object)
    status='activating'
}
$statePath = Join-Path $root 'control\active-cutover.json'
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $statePath), (Join-Path $root 'holds'), (Join-Path $root 'logs') | Out-Null
Write-Utf8NoBom -Path $statePath -Content ($cutoverState | ConvertTo-Json -Depth 6)

try {
    Stop-LegacyQhRuntime
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
        Where-Object { [string]$_.CommandLine -match '(?i)D:\\QHMT5\\supervisor\.ps1' } |
        ForEach-Object { Stop-Process -Id ([int]$_.ProcessId) -Force -ErrorAction Stop }

    Stop-TargetAgent

    foreach ($instance in $instances) { Stop-ExactPort $instance.port }
    foreach ($name in @($instances.name)) {
        $terminalExe = Join-Path $root ("terminals\{0}\terminal64.exe" -f $name)
        Get-CimInstance Win32_Process -Filter "Name='terminal64.exe'" |
            Where-Object { [string]$_.ExecutablePath -eq $terminalExe } |
            ForEach-Object { Stop-Process -Id ([int]$_.ProcessId) -Force -ErrorAction Stop }
    }

    # Refresh database files in the rollback copy only after their bridge owners are stopped.
    foreach ($name in @('by01','ic01','icsys')) {
        $sourceInstance = Join-Path $root "instances\$name"
        $savedInstance = Join-Path $preservedRoot $name
        foreach ($db in Get-ChildItem -LiteralPath $sourceInstance -Recurse -File -Filter '*.db' -ErrorAction SilentlyContinue) {
            $relative = $db.FullName.Substring($sourceInstance.TrimEnd('\').Length).TrimStart('\')
            $savedDb = Join-Path $savedInstance $relative
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $savedDb) | Out-Null
            Copy-Item -LiteralPath $db.FullName -Destination $savedDb -Force
        }
    }

    $stagedAgent = Join-Path $StageRoot 'control\Testgo-MT5Agent-main_v3.py'
    $agentPython = Join-Path $agentRoot 'venv\Scripts\python.exe'
    Copy-Item -LiteralPath $stagedAgent -Destination (Join-Path $agentRoot 'main_v3.py') -Force
    & $agentPython -m py_compile (Join-Path $agentRoot 'main_v3.py')
    if ($LASTEXITCODE -ne 0) { throw 'Patched MT5 Agent compile failed' }

    foreach ($instance in $instances) {
        Set-Content -LiteralPath (Join-Path $root ("holds\{0}.hold" -f $instance.name)) -Value 'cutover hold' -Encoding ASCII
    }

    $replacedRoot = Join-Path $backupRoot 'replaced-instances'
    New-Item -ItemType Directory -Force -Path $replacedRoot | Out-Null
    foreach ($name in $payloadNames) {
        $live = Join-Path $root "instances\$name"
        if (Test-Path -LiteralPath $live) {
            if ($name -notin @('bysys','icsysnew')) { throw "Unexpected live instance blocks promotion: $name" }
            Move-Item -LiteralPath $live -Destination (Join-Path $replacedRoot $name)
        }
        Move-Item -LiteralPath (Join-Path $preparedInstances $name) -Destination $live
        $stateDb = Join-Path $live 'state\idempotency.db'
        if (Test-Path -LiteralPath $stateDb -PathType Leaf) {
            Move-Item -LiteralPath $stateDb -Destination (Join-Path $live 'idempotency.db') -Force
        }
    }
    foreach ($name in $newNames) {
        $live = Join-Path $root "terminals\$name"
        if (Test-Path -LiteralPath $live) { throw "Unexpected live terminal blocks promotion: $name" }
        Move-Item -LiteralPath (Join-Path $preparedTerminals $name) -Destination $live
    }

    $bridgeKey = New-RandomHex 32
    $agentKey = New-RandomHex 32
    $controlRows = @()
    $agentInstances = [ordered]@{}
    $bridgePorts = [ordered]@{}
    foreach ($instance in $instances) {
        $dir = Join-Path $root ("instances\{0}" -f $instance.name)
        $envPath = Join-Path $dir '.env'
        $mainPath = Join-Path $dir 'app\main.py'
        $terminalPath = Join-Path $root ("terminals\{0}\terminal64.exe" -f $instance.name)
        foreach ($required in @($envPath,$mainPath,$terminalPath)) {
            if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "Promoted file missing: $required" }
        }
        $values = Read-Env $envPath
        if ([string]$values.MT5_LOGIN -ne $instance.login -or [string]$values.MT5_SERVER -ne $instance.server -or
            [int]$values.SERVICE_PORT -ne $instance.port) { throw "Promoted identity mismatch: $($instance.name)" }
        $values.API_KEY = $bridgeKey
        $values.MT5_PATH = $terminalPath
        $values.MT5_PORTABLE = '1'
        $values.INSTANCE_NAME = "hustle-mt5-mt5-$($instance.name)"
        Write-Env $values $envPath
        & icacls.exe $envPath /inheritance:r /grant:r 'SYSTEM:F' 'Administrators:F' | Out-Null

        $serviceName = "hustle-mt5-mt5-$($instance.name)"
        $agentInstances[$serviceName] = [ordered]@{
            name=$serviceName
            path=$terminalPath
            account=$instance.login
            password=[string]$values.MT5_PASSWORD
            server=$instance.server
            portable=$true
            bridge_service=$serviceName
        }
        if ($instance.active) { $bridgePorts[$serviceName] = $instance.port }
        $controlRows += [ordered]@{
            name=$instance.name;port=$instance.port;login=$instance.login;server=$instance.server
            active=$instance.active;main_sha256=(Get-FileHash -Algorithm SHA256 -LiteralPath $mainPath).Hash
        }
    }

    $control = [ordered]@{schema_version=1;created_utc=(Get-Date).ToUniversalTime().ToString('o');instances=$controlRows}
    Write-Utf8NoBom -Path (Join-Path $root 'control\testgo-instances.json') -Content ($control | ConvertTo-Json -Depth 8)
    Copy-Item -LiteralPath (Join-Path $StageRoot 'control\Testgo-UnifiedBridgeSupervisor.ps1') -Destination (Join-Path $root 'supervisor.ps1') -Force
    Copy-Item -LiteralPath (Join-Path $StageRoot 'control\Testgo-UnifiedBridgeGuardian.ps1') -Destination (Join-Path $root 'guardian.ps1') -Force

    $configPath = Join-Path $agentRoot 'config.json'
    $agentConfig = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $agentConfig.agent.api_key = $agentKey
    $agentConfig.backend.url = 'https://testadmin.hustle2026.xyz'
    $agentConfig.backend.enabled = $false
    $agentConfig.instance_source = 'file'
    $agentConfig.auto_start_enabled = $false
    $agentConfig.supervisor_root = $root
    $agentConfig | Add-Member -MemberType NoteProperty -Name start_denylist -Value @('by01','ic01','icsys') -Force
    $agentConfig.bridge_service_ports = [pscustomobject]$bridgePorts
    Write-Utf8NoBom -Path $configPath -Content ($agentConfig | ConvertTo-Json -Depth 12)
    Write-Utf8NoBom -Path (Join-Path $agentRoot 'instances.json') -Content ($agentInstances | ConvertTo-Json -Depth 8)
    Write-Utf8NoBom -Path (Join-Path $agentRoot 'bridge_ports.json') -Content ($bridgePorts | ConvertTo-Json -Depth 5)
    $agentJsonPaths = @($configPath,(Join-Path $agentRoot 'instances.json'),(Join-Path $agentRoot 'bridge_ports.json'))
    foreach ($path in $agentJsonPaths) {
        & icacls.exe $path /inheritance:r /grant:r 'SYSTEM:F' 'Administrators:F' | Out-Null
        Assert-NoUtf8Bom $path
    }
    & $agentPython -c 'import json,sys; [json.load(open(p, encoding="utf-8")) for p in sys.argv[1:]]' @agentJsonPaths
    if ($LASTEXITCODE -ne 0) { throw 'Agent JSON parse validation failed' }

    foreach ($instance in $instances) {
        Assert-NoUtf8Bom (Join-Path $root ("instances\{0}\.env" -f $instance.name))
    }

    $secretPath = Join-Path $root 'control\cutover-secrets.json'
    Write-Utf8NoBom -Path $secretPath -Content ([ordered]@{
        agent_api_key=$agentKey
        bridge_api_key=$bridgeKey
        created_utc=(Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json)
    Assert-NoUtf8Bom $secretPath
    & icacls.exe $secretPath /inheritance:r /grant:r 'SYSTEM:F' 'Administrators:F' | Out-Null

    Get-NetFirewallRule -DisplayName 'Testgo bridge from backend' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName 'Testgo bridge from backend' -Direction Inbound -Action Allow -Protocol TCP `
        -LocalPort @('8001-8003','8021-8025','8765','8886-8888') -RemoteAddress '172.31.7.207' -Profile Any | Out-Null
    Get-NetFirewallRule -DisplayName 'Fence old Go backend from bridge' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName 'Fence old Go backend from bridge' -Direction Inbound -Action Block -Protocol TCP `
        -LocalPort @('8001-8003','8021-8025','8765','8886-8888') -RemoteAddress '172.31.2.22' -Profile Any | Out-Null
    Get-NetFirewallRule -DisplayName 'Fence QH backend from bridge' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName 'Fence QH backend from bridge' -Direction Inbound -Action Block -Protocol TCP `
        -LocalPort @('8001-8003','8021-8025','8765','8886-8888') `
        -RemoteAddress @('172.31.36.34','172.31.36.241') -Profile Any | Out-Null

    $supervisorAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\QHMT5\supervisor.ps1"'
    $supervisorTrigger = New-ScheduledTaskTrigger -AtStartup
    $supervisorPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $supervisorSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
    Register-ScheduledTask -TaskName 'Testgo-MT5-Supervisor' -Action $supervisorAction -Trigger $supervisorTrigger `
        -Principal $supervisorPrincipal -Settings $supervisorSettings -Force | Out-Null

    $guardianAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\QHMT5\guardian.ps1"'
    $guardianTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration (New-TimeSpan -Days 3650)
    $guardianPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName 'Testgo-MT5-Guardian' -Action $guardianAction -Trigger $guardianTrigger `
        -Principal $guardianPrincipal -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable) -Force | Out-Null

    Enable-ScheduledTask -TaskName 'MT5Agent-NewBridge' | Out-Null
    Start-ScheduledTask -TaskName 'MT5Agent-NewBridge'
    $agentDeadline = (Get-Date).AddSeconds(30)
    while (-not (Get-NetTCPConnection -State Listen -LocalPort 8765 -ErrorAction SilentlyContinue)) {
        if ((Get-Date) -ge $agentDeadline) { throw 'Target Agent startup timeout' }
        Start-Sleep -Seconds 2
    }
    foreach ($serviceName in @('hustle-mt5-mt5-by01','hustle-mt5-mt5-ic01','hustle-mt5-mt5-icsys')) {
        $statusCode = 0
        $response = $null
        $request = [System.Net.HttpWebRequest]::Create(
            ("http://127.0.0.1:8765/instances/{0}/start" -f $serviceName)
        )
        $request.Method = 'POST'
        $request.Timeout = 5000
        $request.ReadWriteTimeout = 5000
        $request.AllowAutoRedirect = $false
        $request.Headers.Add('X-API-Key', $agentKey)
        try {
            $response = $request.GetResponse()
            $statusCode = [int]$response.StatusCode
        } catch [System.Net.WebException] {
            if ($null -eq $_.Exception.Response) { throw }
            $response = $_.Exception.Response
            $statusCode = [int]$response.StatusCode
        } finally {
            if ($null -ne $response) { $response.Close() }
        }
        if ($statusCode -ne 409) { throw "Agent start deny policy failed: $serviceName HTTP $statusCode" }
    }

    foreach ($name in $activeNames) { Remove-Item -LiteralPath (Join-Path $root "holds\$name.hold") -Force }
    foreach ($name in $disabledNames) {
        if (-not (Test-Path -LiteralPath (Join-Path $root "holds\$name.hold"))) { throw "Disabled hold missing: $name" }
    }
    Start-ScheduledTask -TaskName 'Testgo-MT5-Supervisor'
    $healthRows = Wait-TargetHealth
    Assert-AgentHealth $agentKey

    foreach ($instance in $instances | Where-Object { -not $_.active }) {
        if (Get-NetTCPConnection -State Listen -LocalPort $instance.port -ErrorAction SilentlyContinue) {
            throw "Disabled instance is listening: $($instance.name)"
        }
        $terminalExe = Join-Path $root ("terminals\{0}\terminal64.exe" -f $instance.name)
        if (Get-CimInstance Win32_Process -Filter "Name='terminal64.exe'" -ErrorAction SilentlyContinue |
            Where-Object { [string]$_.ExecutablePath -eq $terminalExe }) {
            throw "Disabled terminal is running: $($instance.name)"
        }
    }

    foreach ($instance in $instances | Where-Object active) {
        $baseline = @($sourceFence.instances | Where-Object { $_.name -eq $instance.name })
        if ($baseline.Count -ne 1) { throw "Source position baseline missing: $($instance.name)" }
        $envValues = Read-Env (Join-Path $root "instances\$($instance.name)\.env")
        $response = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/mt5/positions" -f $instance.port) `
            -Headers @{'X-API-Key'=[string]$envValues.API_KEY} -TimeoutSec 8
        $fingerprint = Get-PositionFingerprint $response
        if ([int]$fingerprint.count -ne [int]$baseline[0].position_count -or
            [string]$fingerprint.sha256 -ne [string]$baseline[0].position_sha256) {
            throw "Position fingerprint mismatch: $($instance.name)"
        }
    }

    $legacyQhListeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalPort -in $legacyQhPorts })
    $legacyQhEnabledTasks = @(Get-ScheduledTask -ErrorAction SilentlyContinue |
        Where-Object { $_.TaskName -in $legacyQhTasks -and $_.Settings.Enabled })
    if ($legacyQhListeners.Count -ne 0 -or $legacyQhEnabledTasks.Count -ne 0) {
        throw 'Legacy QH ports, tasks or connections remain after target activation'
    }
    Assert-BackendConnectionsFenced

    $cutoverState.status = 'target_active_backend_not_switched'
    $cutoverState.completed_utc = (Get-Date).ToUniversalTime().ToString('o')
    Write-Utf8NoBom -Path $statePath -Content ($cutoverState | ConvertTo-Json -Depth 6)
    [ordered]@{status=$cutoverState.status;active=8;held=3;agent_listener=$true;secrets_printed=$false;backup_root=$backupRoot} | ConvertTo-Json -Compress
} catch {
    $failureMessage = $_.Exception.Message
    foreach ($name in $activeNames) {
        Set-Content -LiteralPath (Join-Path $root "holds\$name.hold") -Value 'cutover failure hold' -Encoding ASCII -ErrorAction SilentlyContinue
    }
    Stop-ManagedTarget
    $cutoverState.status = 'target_activation_failed_fenced'
    $cutoverState.error = $failureMessage
    $cutoverState.failed_utc = (Get-Date).ToUniversalTime().ToString('o')
    Write-Utf8NoBom -Path $statePath -Content ($cutoverState | ConvertTo-Json -Depth 6)
    # Do not revive the legacy Go/QH runtime here. The source Test bridge is
    # the rollback owner and must be independently unfenced after this target
    # has been proven stopped.
    throw "Target activation failed and remains fenced: $failureMessage"
}
