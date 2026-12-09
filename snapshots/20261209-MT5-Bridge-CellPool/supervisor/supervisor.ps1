[CmdletBinding()]
param(
    [string]$ControlPath = 'D:\QHMT5\control\testgo-v15r5-inplace-dedup.json',
    [switch]$Once
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$ExpectedReleaseId = 'testgo-unified-bridge-v15r5-inplace-dedup'
$ExpectedInstanceId = 'i-042fed5ae49481f3a'
$ExpectedPrivateIp = '172.31.5.62'
$HoldRoot = 'D:\QHMT5\holds'
$LogPath = 'D:\QHMT5\logs\testgo-v15r5-inplace-dedup-supervisor.log'
$ColdStartSeconds = 900
$HealthIntervalSeconds = 10
$RestartCooldownSeconds = 180
$MaxTickAgeMs = 30000
$HoldRecoveryAgeSeconds = 300
$AutoRecoverSources = @('by02','bysys','ic02','ic03','ic02-0','ic03-0','icsysnew','ic05')
$CapabilityIntervalSeconds = 60
$SecretRoot = 'C:\ProgramData\Testgo\secrets'
$MinRuntimeServerArtifactBytes = 1024
$MaxRuntimeServerArtifactBytes = 16MB
$script:LastCompositeHealthReason = 'not_checked'
$script:LastCapabilityCheck = @{}
$script:LastCapabilityOk = @{}

function Write-Log([string]$Message) {
    Add-Content -LiteralPath $LogPath -Value ("{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff'), $Message) -Encoding UTF8
}

function Get-InstanceId {
    $token = Invoke-RestMethod -Method Put -Uri 'http://169.254.169.254/latest/api/token' `
        -Headers @{'X-aws-ec2-metadata-token-ttl-seconds'='60'} -TimeoutSec 3
    $document = Invoke-RestMethod -Uri 'http://169.254.169.254/latest/dynamic/instance-identity/document' `
        -Headers @{'X-aws-ec2-metadata-token'=[string]$token} -TimeoutSec 3
    return [string]$document.instanceId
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

function Assert-TerminalRuntimeArtifacts($Instance) {
    $family = [string]$Instance.family
    $policyProperty = $script:control.terminal_binary_artifacts.PSObject.Properties[$family]
    if ($null -eq $policyProperty) {throw "Unknown terminal family: $family"}
    $policy = $policyProperty.Value
    $binaryPath = [string]$Instance.terminal_path
    $binary = Get-Item -LiteralPath $binaryPath -Force -ErrorAction Stop
    if ([string]$Instance.required_terminal_sha256 -ne [string]$policy.sha256 -or
        [int64]$binary.Length -ne [int64]$policy.bytes -or
        (Get-FileHash -Algorithm SHA256 -LiteralPath $binaryPath).Hash -ne [string]$policy.sha256 -or
        [string]$binary.VersionInfo.FileVersion -ne [string]$policy.version -or
        [string]$binary.VersionInfo.ProductVersion -ne [string]$policy.version -or
        [string]$binary.VersionInfo.FileDescription -ne [string]$policy.file_description -or
        [string]$binary.VersionInfo.CompanyName -ne [string]$policy.company_name) {
        throw "Broker terminal binary policy mismatch: $($Instance.source_name)"
    }
    if ([string]$Instance.required_server_artifact -ne [string]$policy.server_artifact) {
        throw "Broker server artifact family mismatch: $($Instance.source_name)"
    }
    $serverPath = Join-Path (Split-Path -Parent $binaryPath) 'Config\servers.dat'
    if (-not (Test-Path -LiteralPath $serverPath -PathType Leaf)) {
        throw "Broker runtime server artifact missing: $($Instance.source_name)"
    }
    $server = Get-Item -LiteralPath $serverPath -Force -ErrorAction Stop
    if ($server.PSIsContainer -or
        ($server.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 -or
        [int64]$server.Length -lt $MinRuntimeServerArtifactBytes -or
        [int64]$server.Length -gt $MaxRuntimeServerArtifactBytes) {
        throw "Broker runtime server artifact is unsafe or implausible: $($Instance.source_name)"
    }
}

function Get-SecretValue([string]$Path, [string]$Name) {
    if ([string]::IsNullOrWhiteSpace($Path)) { throw "Secret reference missing: $Name" }
    $approved = [IO.Path]::GetFullPath($SecretRoot).TrimEnd('\') + '\'
    $fullPath = [IO.Path]::GetFullPath($Path)
    if (-not $fullPath.StartsWith($approved, [StringComparison]::OrdinalIgnoreCase) -or
        -not (Test-Path -LiteralPath $fullPath -PathType Leaf)) {
        throw "Secret reference invalid: $Name"
    }
    $item = Get-Item -LiteralPath $fullPath -Force
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Secret reference is a reparse point: $Name"
    }
    $acl = Get-Acl -LiteralPath $fullPath
    if (-not $acl.AreAccessRulesProtected) { throw "Secret ACL inheritance enabled: $Name" }
    $allowed = @('S-1-5-18','S-1-5-32-544')
    $rules = @($acl.Access)
    $sids = @($rules | ForEach-Object {
        $_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
    } | Sort-Object -Unique)
    if ($rules.Count -ne 2 -or (Compare-Object ($allowed | Sort-Object) $sids)) {
        throw "Secret ACL is not restricted: $Name"
    }
    $value = (Get-Content -LiteralPath $fullPath -Raw -Encoding UTF8).Trim()
    if ([string]::IsNullOrWhiteSpace($value) -or $value -match '[\r\n]') {
        throw "Secret value invalid: $Name"
    }
    return $value
}

function Get-BridgeProcesses($Instance) {
    $portPattern = '(?i)--port\s+' + [regex]::Escape([string]$Instance.port) + '(?:\s|$)'
    return @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { [string]$_.CommandLine -match $portPattern })
}

function Get-ManagedBridgeProcesses($Instance) {
    $pidPath = Join-Path ([string]$Instance.instance_dir) 'bridge.pid'
    if (-not (Test-Path -LiteralPath $pidPath -PathType Leaf)) { return @() }
    $managedPid = 0
    if (-not [int]::TryParse((Get-Content -LiteralPath $pidPath -Raw).Trim(), [ref]$managedPid)) { return @() }
    $processes = @(Get-BridgeProcesses $Instance)
    $root = @($processes | Where-Object { [int]$_.ProcessId -eq $managedPid })
    if ($root.Count -ne 1 -or [string]$root[0].ExecutablePath -ne [string]$Instance.python_path) { return @() }
    $byPid = @{}
    foreach ($process in $processes) { $byPid[[int]$process.ProcessId] = $process }
    foreach ($process in $processes) {
        $cursor = $process
        $owned = ([int]$cursor.ProcessId -eq $managedPid)
        for ($depth = 0; -not $owned -and $depth -lt 8; $depth++) {
            $parentId = [int]$cursor.ParentProcessId
            if (-not $byPid.ContainsKey($parentId)) { break }
            $cursor = $byPid[$parentId]
            $owned = ([int]$cursor.ProcessId -eq $managedPid)
        }
        if (-not $owned) { return @() }
    }
    return @($processes)
}

function Get-Listeners($Instance) {
    return @(Get-NetTCPConnection -State Listen -LocalPort ([int]$Instance.port) -ErrorAction SilentlyContinue)
}

function Get-TerminalProcesses($Instance) {
    return @(Get-CimInstance Win32_Process -Filter "Name='terminal64.exe'" -ErrorAction SilentlyContinue |
        Where-Object { [string]$_.ExecutablePath -eq [string]$Instance.terminal_path })
}

function Get-HoldPath($Instance) {
    return Join-Path $HoldRoot (([string]$Instance.source_name) + '.hold')
}

function Test-HoldRecoveryEligible($Instance) {
    # A restart-health hold is a circuit breaker, not a permanent disable.
    # During the broker's closed window, stale ticks are expected and the hold
    # must remain. Once the normal market session is open again, let the
    # supervisor make one fresh start attempt; a still-stale bridge will fail
    # the normal health wait and be held again with a new timestamp.
    $holdPath = Get-HoldPath $Instance
    if ([string]$Instance.source_name -notin $AutoRecoverSources) { return $false }
    if (-not (Test-Path -LiteralPath $holdPath -PathType Leaf)) { return $false }
    $reason = (Get-Content -LiteralPath $holdPath -Raw -ErrorAction SilentlyContinue).Trim()
    if ($reason -ne 'restart health failure') { return $false }
    if (-not (Test-GoldTickFreshnessRequired ([datetime]::UtcNow))) { return $false }
    $age = (([datetime]::UtcNow) - (Get-Item -LiteralPath $holdPath).LastWriteTimeUtc).TotalSeconds
    return ($age -ge $HoldRecoveryAgeSeconds)
}

function Try-RecoverHold($Instance) {
    if (-not (Test-HoldRecoveryEligible $Instance)) { return $false }
    $holdPath = Get-HoldPath $Instance
    Remove-Item -LiteralPath $holdPath -Force
    Write-Log "auto-recover-hold source=$($Instance.source_name) reason=market-session-open"
    return $true
}

function Assert-StaticIdentity($Instance) {
    $instanceDir = [string]$Instance.instance_dir
    $appDir = Join-Path $instanceDir 'app'
    $envPath = Join-Path $instanceDir '.env'
    $mainPath = Join-Path $appDir 'main.py'
    $dbPath = Join-Path $appDir 'idempotency.db'
    $logsPath = Join-Path $instanceDir 'logs'
    foreach ($directory in @($instanceDir, $appDir, $logsPath, (Split-Path -Parent ([string]$Instance.terminal_path)))) {
        if (-not (Test-Path -LiteralPath $directory -PathType Container)) {
            throw "Existing runtime directory missing: $directory"
        }
    }
    foreach ($file in @($envPath, $mainPath, $dbPath, [string]$Instance.terminal_path, [string]$Instance.python_path)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            throw "Required runtime file missing: $file"
        }
    }
    Assert-TerminalRuntimeArtifacts $Instance
    $envValues = Read-Env $envPath
    if ([string]$envValues.MT5_LOGIN -ne [string]$Instance.login -or
        [string]$envValues.MT5_SERVER -ne [string]$Instance.server -or
        [string]$envValues.MT5_PATH -ne [string]$Instance.terminal_path -or
        [int]$envValues.SERVICE_PORT -ne [int]$Instance.port -or
        [string]$envValues.INSTANCE_NAME -ne [string]$Instance.service_name -or
        [string]$envValues.BUSINESS_ROLE -ne [string]$Instance.business_role) {
        throw "Runtime identity mismatch: $($Instance.source_name)"
    }
    if ([string]$Instance.business_role -eq 'quote_only' -and [string]$envValues.TRADE_ENABLED -ne '0') {
        throw "Quote-only runtime is not fail closed: $($Instance.source_name)"
    }
    if ($envValues.Contains('API_KEY') -or $envValues.Contains('MT5_PASSWORD')) {
        throw "Inline runtime secret key is forbidden: $($Instance.source_name)"
    }
    [void](Get-SecretValue ([string]$envValues.API_KEY_FILE) "bridge API key for $($Instance.source_name)")
    [void](Get-SecretValue ([string]$envValues.MT5_PASSWORD_FILE) "MT5 password for $($Instance.source_name)")
    $mainHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $mainPath).Hash
    if ($mainHash -ne [string]$Instance.main_sha256) {
        throw "Source bridge SHA mismatch: $($Instance.source_name)"
    }
}

function Assert-SingleOwner($Instance, [switch]$RequireRunning) {
    $bridges = @(Get-BridgeProcesses $Instance)
    $managed = @(Get-ManagedBridgeProcesses $Instance)
    $managedPids = @($managed | ForEach-Object { [int]$_.ProcessId })
    $listeners = @(Get-Listeners $Instance)
    $terminals = @(Get-TerminalProcesses $Instance)
    if ($listeners.Count -gt 1 -or $terminals.Count -gt 1) {
        throw "Duplicate owner: $($Instance.source_name) bridges=$($bridges.Count) listeners=$($listeners.Count) terminals=$($terminals.Count)"
    }
    if ($RequireRunning) {
        if ($managed.Count -eq 0 -or $listeners.Count -ne 1 -or $terminals.Count -ne 1) {
            throw "Owner incomplete: $($Instance.source_name)"
        }
        if ([int]$listeners[0].OwningProcess -notin $managedPids) {
            throw "Listener owner mismatch: $($Instance.source_name)"
        }
    } elseif ($listeners.Count -gt 0 -and [int]$listeners[0].OwningProcess -notin @($bridges | ForEach-Object {[int]$_.ProcessId})) {
        throw "Foreign listener: $($Instance.source_name)"
    }
}

function Invoke-BridgeGet($Instance, [string]$Path, [switch]$Public) {
    $envValues = Read-Env (Join-Path ([string]$Instance.instance_dir) '.env')
    $bridgeKey = $null
    try {
        $headers = @{}
        if (-not $Public) {
            $bridgeKey = Get-SecretValue ([string]$envValues.API_KEY_FILE) "bridge API key for $($Instance.source_name)"
            $headers = @{'X-API-Key'=$bridgeKey}
        }
        return Invoke-RestMethod -Uri ("http://127.0.0.1:{0}{1}" -f $Instance.port, $Path) -Headers $headers -TimeoutSec 6
    } finally {
        $bridgeKey = $null
    }
}

function Test-GoldTickFreshnessRequired([datetime]$UtcNow) {
    $utc = $UtcNow.ToUniversalTime()
    $marchFirst = [datetime]::new($utc.Year,3,1,0,0,0,[DateTimeKind]::Utc)
    $marchFirstSunday = $marchFirst.AddDays((7 - [int]$marchFirst.DayOfWeek) % 7)
    $dstStart = $marchFirstSunday.AddDays(7).AddHours(7)
    $novemberFirst = [datetime]::new($utc.Year,11,1,0,0,0,[DateTimeKind]::Utc)
    $dstEnd = $novemberFirst.AddDays((7 - [int]$novemberFirst.DayOfWeek) % 7).AddHours(6)
    $isDst = ($utc -ge $dstStart -and $utc -lt $dstEnd)
    $closeMinute = if ($isDst) {21 * 60} else {22 * 60}
    $openMinute = $closeMinute + 60
    $minute = $utc.Hour * 60 + $utc.Minute
    if ($utc.DayOfWeek -eq [DayOfWeek]::Saturday) { return $false }
    if ($utc.DayOfWeek -eq [DayOfWeek]::Friday -and $minute -ge ($closeMinute - 5)) { return $false }
    if ($utc.DayOfWeek -eq [DayOfWeek]::Sunday -and $minute -lt ($openMinute + 10)) { return $false }
    if ($utc.DayOfWeek -notin @([DayOfWeek]::Friday,[DayOfWeek]::Saturday,[DayOfWeek]::Sunday) -and
        $minute -ge ($closeMinute - 5) -and $minute -lt ($openMinute + 10)) { return $false }
    return $true
}

function Test-TradeCapabilityHealthy($Instance) {
    $name = [string]$Instance.source_name
    $now = Get-Date
    if ($script:LastCapabilityCheck.ContainsKey($name) -and
        (($now - [datetime]$script:LastCapabilityCheck[$name]).TotalSeconds -lt $CapabilityIntervalSeconds)) {
        return ($script:LastCapabilityOk.ContainsKey($name) -and [bool]$script:LastCapabilityOk[$name])
    }
    try {
        $capability = Invoke-BridgeGet $Instance '/mt5/runtime/trade-capability'
        $expectedTradeEnabled = ([string]$Instance.business_role -eq 'trading')
        $envValues = Read-Env (Join-Path ([string]$Instance.instance_dir) '.env')
        $readOnlyProvisioning = ([string]$Instance.source_name -eq 'ic05' -and [string]$envValues.TRADE_ENABLED -eq '0')
        if ([string]$capability.login -ne [string]$Instance.login -or
            $capability.terminal_connected -ne $true -or
            ($capability.bridge_trade_enabled -ne $expectedTradeEnabled -and -not $readOnlyProvisioning)) {
            $script:LastCompositeHealthReason = 'trade_capability_identity_or_role'
            return $false
        }
        $expectedTerminalRoot = [IO.Path]::GetDirectoryName(
            [IO.Path]::GetFullPath([string]$Instance.terminal_path)).TrimEnd('\')
        $reportedTerminalPath = [string]$capability.terminal_path
        $reportedDataPath = [string]$capability.terminal_data_path
        if ([string]::IsNullOrWhiteSpace($reportedTerminalPath) -or
            [string]::IsNullOrWhiteSpace($reportedDataPath) -or
            -not ([IO.Path]::GetFullPath($reportedTerminalPath).TrimEnd('\')).Equals(
                $expectedTerminalRoot,[StringComparison]::OrdinalIgnoreCase) -or
            -not ([IO.Path]::GetFullPath($reportedDataPath).TrimEnd('\')).Equals(
                $expectedTerminalRoot,[StringComparison]::OrdinalIgnoreCase)) {
            $script:LastCompositeHealthReason = 'portable_terminal_data_path_identity'
            return $false
        }
        if ($expectedTradeEnabled -and -not $readOnlyProvisioning -and -not (
            $capability.terminal_trade_allowed -eq $true -and
            $capability.terminal_tradeapi_disabled -eq $false -and
            $capability.account_trade_allowed -eq $true -and
            $capability.account_trade_expert -eq $true
        )) {
            $script:LastCompositeHealthReason = 'algorithm_trading_gate'
            return $false
        }
        if (-not $expectedTradeEnabled) {
            $envValues = Read-Env (Join-Path ([string]$Instance.instance_dir) '.env')
            $bridgeKey = $null
            try {
                $bridgeKey = Get-SecretValue ([string]$envValues.API_KEY_FILE) `
                    "bridge API key for $($Instance.source_name)"
                $statusCode = 0
                try {
                    $response = Invoke-WebRequest -Method Post `
                        -Uri ("http://127.0.0.1:{0}/mt5/order" -f $Instance.port) `
                        -Headers @{'X-API-Key'=$bridgeKey} -ContentType 'application/json' `
                        -Body '{}' -TimeoutSec 6
                    $statusCode = [int]$response.StatusCode
                } catch {
                    if ($null -eq $_.Exception.Response) { throw }
                    $statusCode = [int]$_.Exception.Response.StatusCode
                }
                if ($statusCode -ne 403) {
                    $script:LastCompositeHealthReason = "quote_only_trade_gate_http_$statusCode"
                    return $false
                }
            } finally { $bridgeKey = $null }
        }
        $script:LastCapabilityCheck[$name] = $now
        $script:LastCapabilityOk[$name] = $true
        return $true
    } catch {
        $script:LastCompositeHealthReason = "trade_capability_exception=$($_.Exception.Message)"
        return $false
    }
}

function Test-CompositeHealthy($Instance) {
    try {
        Assert-StaticIdentity $Instance
        Assert-SingleOwner $Instance -RequireRunning
        $health = Invoke-BridgeGet $Instance '/health' -Public
        if ([string]$health.status -ne 'ok' -or $health.mt5 -ne $true -or
            [string]$health.service -ne 'mt5-bridge' -or
            [string]$health.instance -ne [string]$Instance.service_name) {
            $script:LastCompositeHealthReason = 'health_schema_or_mt5_state'
            return $false
        }
        $account = Invoke-BridgeGet $Instance '/mt5/account/info'
        if ([string]$account.login -ne [string]$Instance.login -or
            [string]$account.server -ne [string]$Instance.server) {
            $script:LastCompositeHealthReason = 'account_identity'
            return $false
        }
        if (-not (Test-TradeCapabilityHealthy $Instance)) { return $false }
        $tick = Invoke-BridgeGet $Instance ("/mt5/tick/{0}" -f [uri]::EscapeDataString([string]$Instance.symbol))
        $observedAge = $tick.PSObject.Properties['observed_age_ms']
        $ageMs = if ($null -eq $observedAge -or $null -eq $observedAge.Value) {
            $null
        } else {
            [double]$observedAge.Value
        }
        $freshnessRequired = Test-GoldTickFreshnessRequired ([datetime]::UtcNow)
        if ($null -eq $ageMs -and [string]$Instance.source_name -eq 'ic05' -and [long]$tick.time_msc -gt 0) {
            $ageMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() - [long]$tick.time_msc
        }
        $invalidObservedAge = (($null -ne $ageMs -and $ageMs -lt 0) -or
            ($freshnessRequired -and ($null -eq $ageMs -or $ageMs -gt $MaxTickAgeMs)))
        if ([double]$tick.bid -le 0 -or [double]$tick.ask -le 0 -or [double]$tick.ask -lt [double]$tick.bid -or
            [long]$tick.time_msc -le 0 -or $invalidObservedAge) {
            $script:LastCompositeHealthReason = "tick bid=$($tick.bid) ask=$($tick.ask) time_msc=$($tick.time_msc) observed_age_ms=$ageMs freshness_required=$freshnessRequired"
            return $false
        }
        $script:LastCompositeHealthReason = 'ok'
        return $true
    } catch {
        $script:LastCompositeHealthReason = "exception=$($_.Exception.Message)"
        return $false
    }
}

function Start-Bridge($Instance) {
    Assert-StaticIdentity $Instance
    if (Test-Path -LiteralPath (Get-HoldPath $Instance) -PathType Leaf) {
        Write-Log "held-refuse-start source=$($Instance.source_name) slot=$($Instance.target_slot)"
        return $false
    }
    Assert-SingleOwner $Instance
    if (@(Get-Listeners $Instance).Count -gt 0) { return $true }
    if (@(Get-BridgeProcesses $Instance).Count -gt 0) {
        throw "Orphan bridge process: $($Instance.source_name)"
    }
    $instanceDir = [string]$Instance.instance_dir
    $appDir = Join-Path $instanceDir 'app'
    $outPath = Join-Path $instanceDir 'logs\bridge.out.log'
    $errPath = Join-Path $instanceDir 'logs\bridge.err.log'
    $envValues = Read-Env (Join-Path $instanceDir '.env')
    $bridgeKey = Get-SecretValue ([string]$envValues.API_KEY_FILE) "bridge API key for $($Instance.source_name)"
    $mt5Password = Get-SecretValue ([string]$envValues.MT5_PASSWORD_FILE) "MT5 password for $($Instance.source_name)"
    $previousApiKey = [Environment]::GetEnvironmentVariable('API_KEY', 'Process')
    $previousPassword = [Environment]::GetEnvironmentVariable('MT5_PASSWORD', 'Process')
    $previousUnbuffered = [Environment]::GetEnvironmentVariable('PYTHONUNBUFFERED', 'Process')
    try {
        [Environment]::SetEnvironmentVariable('API_KEY', $bridgeKey, 'Process')
        [Environment]::SetEnvironmentVariable('MT5_PASSWORD', $mt5Password, 'Process')
        [Environment]::SetEnvironmentVariable('PYTHONUNBUFFERED', '1', 'Process')
        $process = Start-Process -FilePath ([string]$Instance.python_path) -ArgumentList @(
            '-m','uvicorn','main:app','--host','0.0.0.0','--port',[string]$Instance.port,
            '--workers','1','--timeout-keep-alive','3','--timeout-graceful-shutdown','15'
        ) -WorkingDirectory $appDir -RedirectStandardOutput $outPath -RedirectStandardError $errPath `
            -WindowStyle Hidden -PassThru
    } finally {
        [Environment]::SetEnvironmentVariable('API_KEY', $previousApiKey, 'Process')
        [Environment]::SetEnvironmentVariable('MT5_PASSWORD', $previousPassword, 'Process')
        [Environment]::SetEnvironmentVariable('PYTHONUNBUFFERED', $previousUnbuffered, 'Process')
        $bridgeKey = $null
        $mt5Password = $null
    }
    Set-Content -LiteralPath (Join-Path $instanceDir 'bridge.pid') -Value ([string]$process.Id) -Encoding ASCII
    Write-Log "started source=$($Instance.source_name) slot=$($Instance.target_slot) port=$($Instance.port) pid=$($process.Id)"
    return $true
}

function Stop-Bridge($Instance) {
    $name = [string]$Instance.source_name
    [void]$script:LastCapabilityCheck.Remove($name)
    [void]$script:LastCapabilityOk.Remove($name)
    Assert-SingleOwner $Instance
    $bridges = @(Get-ManagedBridgeProcesses $Instance)
    $bridgePids = @($bridges | ForEach-Object {[int]$_.ProcessId})
    $listeners = @(Get-Listeners $Instance)
    if ($listeners.Count -gt 0) {
        if ($bridges.Count -eq 0 -or [int]$listeners[0].OwningProcess -notin $bridgePids) {
            throw "Refusing to stop foreign owner: $($Instance.source_name)"
        }
    }
    foreach ($process in @($bridges | Sort-Object ProcessId -Descending)) {
        Stop-Process -Id ([int]$process.ProcessId) -Force -ErrorAction Stop
    }
    foreach ($process in @(Get-TerminalProcesses $Instance)) {
        Stop-Process -Id ([int]$process.ProcessId) -Force -ErrorAction Stop
    }
    Remove-Item -LiteralPath (Join-Path ([string]$Instance.instance_dir) 'bridge.pid') -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500
    Assert-SingleOwner $Instance
    Write-Log "stopped source=$($Instance.source_name) slot=$($Instance.target_slot)"
}

function Wait-Healthy($Instance, [int]$TimeoutSeconds) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $lastReason = ''
    do {
        if (Test-CompositeHealthy $Instance) { return $true }
        if ($script:LastCompositeHealthReason -ne $lastReason) {
            $lastReason = $script:LastCompositeHealthReason
            Write-Log "waiting-health source=$($Instance.source_name) reason=$lastReason"
        }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    Write-Log "health-timeout source=$($Instance.source_name) reason=$($script:LastCompositeHealthReason)"
    return $false
}

if (-not (Test-Path -LiteralPath $ControlPath -PathType Leaf)) { throw "Control map missing: $ControlPath" }
if ((Get-InstanceId) -ne $ExpectedInstanceId) { throw 'Target instance identity mismatch' }
$ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Select-Object -ExpandProperty IPAddress)
if ($ExpectedPrivateIp -notin $ips) { throw 'Target private IP mismatch' }
$control = Get-Content -LiteralPath $ControlPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ([string]$control.release_id -ne $ExpectedReleaseId -or @($control.instances).Count -ne 9 -or
    [int]$control.new_runtime_directories -ne 1 -or [int]$control.new_bridge_ports -ne 1) {
    throw 'Control map release/count/boundary mismatch'
}
if (-not (Test-Path -LiteralPath $HoldRoot -PathType Container) -or
    -not (Test-Path -LiteralPath (Split-Path -Parent $LogPath) -PathType Container)) {
    throw 'Existing supervisor directories are missing'
}
foreach ($instance in $control.instances) {
    # A held slot is intentionally stopped and may retain an older broker
    # terminal artifact.  Do not let its dormant fingerprint block active
    # instances from being supervised; held slots are still fenced below.
    if (Test-Path -LiteralPath (Get-HoldPath $instance) -PathType Leaf) { continue }
    Assert-StaticIdentity $instance
}

$mutex = New-Object System.Threading.Mutex($false, 'Global\TestgoV15R5InPlaceDedupSupervisor')
try {
    if (-not $mutex.WaitOne(0)) { exit 0 }
} catch { exit 2 }

try {
    if ($Once) {
        $rows = foreach ($instance in $control.instances) {
            [ordered]@{
                source_name = [string]$instance.source_name
                target_slot = [string]$instance.target_slot
                port = [int]$instance.port
                held = (Test-Path -LiteralPath (Get-HoldPath $instance) -PathType Leaf)
                healthy = (Test-CompositeHealthy $instance)
                bridge_processes = @(Get-BridgeProcesses $instance).Count
                listeners = @(Get-Listeners $instance).Count
                terminal_processes = @(Get-TerminalProcesses $instance).Count
            }
        }
        $rows | ConvertTo-Json -Depth 5 -Compress
        exit 0
    }

    # Launch every canonical owner before waiting for quote freshness. A newly
    # authorized terminal can expose its cached tick for several minutes; a
    # sequential start would otherwise keep the other seven terminals offline
    # and fail the whole activation on the first account.
    $startedInstances = @()
    foreach ($instance in $control.instances) {
        if (Test-Path -LiteralPath (Get-HoldPath $instance) -PathType Leaf) {
            if (Try-RecoverHold $instance) {
                # Continue through the normal cold-start path below.
            } else {
                Stop-Bridge $instance
                continue
            }
        }
        if (-not (Test-CompositeHealthy $instance)) {
            Stop-Bridge $instance
            [void](Start-Bridge $instance)
            $startedInstances += $instance
        }
        Start-Sleep -Seconds 2
    }
    foreach ($instance in $startedInstances) {
        if (-not (Wait-Healthy $instance $ColdStartSeconds)) {
            Set-Content -LiteralPath (Get-HoldPath $instance) -Value 'cold-start health failure' -Encoding ASCII
            Stop-Bridge $instance
            Write-Log "cold-start-failed-held source=$($instance.source_name) reason=$script:LastCompositeHealthReason"
            continue
        }
    }

    $failures = @{}
    $lastRestart = @{}
    foreach ($instance in $control.instances) {
        $failures[[string]$instance.source_name] = 0
        $lastRestart[[string]$instance.source_name] = [datetime]::MinValue
    }
    while ($true) {
        foreach ($instance in $control.instances) {
            $name = [string]$instance.source_name
            try {
                if (Test-Path -LiteralPath (Get-HoldPath $instance) -PathType Leaf) {
                    if (-not (Try-RecoverHold $instance)) {
                        Stop-Bridge $instance
                        $failures[$name] = 0
                        continue
                    }
                    # The hold was released at session open; use the normal
                    # health/start path in this same cycle.
                }
                if (Test-CompositeHealthy $instance) {
                    $failures[$name] = 0
                    continue
                }
                $failures[$name] = [int]$failures[$name] + 1
                Write-Log "unhealthy source=$name count=$($failures[$name])"
                if ($failures[$name] -lt 3) { continue }
                if (((Get-Date) - $lastRestart[$name]).TotalSeconds -lt $RestartCooldownSeconds) { continue }
                Stop-Bridge $instance
                Start-Sleep -Seconds 2
                [void](Start-Bridge $instance)
                if (-not (Wait-Healthy $instance $ColdStartSeconds)) {
                    Set-Content -LiteralPath (Get-HoldPath $instance) -Value 'restart health failure' -Encoding ASCII
                    Stop-Bridge $instance
                    Write-Log "restart-failed-held source=$name"
                }
                $lastRestart[$name] = Get-Date
                $failures[$name] = 0
            } catch {
                $failures[$name] = [int]$failures[$name] + 1
                Write-Log "loop-error source=$name error=$($_.Exception.Message)"
            }
        }
        Start-Sleep -Seconds $HealthIntervalSeconds
    }
} finally {
    try { $mutex.ReleaseMutex() | Out-Null } catch {}
    $mutex.Dispose()
}
