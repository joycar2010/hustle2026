[CmdletBinding()]
param(
    [ValidateSet('Offline','PreActivation','Live','Fenced')]
    [string]$Phase = 'Offline',
    [string]$ControlPath = '',
    [string]$PayloadRoot = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$ExpectedReleaseId = 'testgo-unified-bridge-v15r5-inplace-dedup'
$ExpectedTargetId = 'i-042fed5ae49481f3a'
$ExpectedTargetIp = '172.31.5.62'
$ExpectedTargetComputer = 'EC2AMAZ-2SH9D10'
$ExpectedActiveLogins = @('3971962','6380983','2325036','15022679','15021108','15017157','15018228','15018846')
$ExpectedTombstoneLogins = @('2163899','15016910','15015331')
$ExpectedReusedLogins = @('3971962','6380983','2325036','15022679','15021108','15017157','15018228','15018846')
$ExpectedTerminalStateResetPaths = @('Bases','Logs','MQL5\Logs','MQL5\Profiles','Config\accounts.dat')
$ExpectedForbiddenCacheExtensions = @('.hcc','.tkc')
$MinRuntimeServerArtifactBytes = 1024
$MaxRuntimeServerArtifactBytes = 16MB
$ControlledPorts = @(8002,8003,8022,8023,8024,8025,8886,8887,8765)
$RetiredPorts = @(8001,8021,8041,8042,8061,8062,8063,8064,8065,8066,8067,8068,8101,8600,8888)
$ExpectedRetiredRuntimePaths = @(
    'D:\QHMT5\instances\by01','D:\QHMT5\terminals\by01',
    'D:\QHMT5\instances\ic01','D:\QHMT5\terminals\ic01',
    'D:\QHMT5\instances\icsys','D:\QHMT5\terminals\icsys',
    'D:\QHCELL\pool\s1','D:\QHCELL\pool\s2','D:\QHCELL\pool\s3','D:\QHCELL\pool\s4',
    'D:\QHCELL\pool\m1','D:\QHCELL\pool\m2',
    'D:\QHCELL\pool\m3','D:\QHCELL\pool\m4',
    'D:\MT4LAB\terminals','D:\MT4LAB\agent','D:\MT4LAB\instances',
    'D:\QHMT5\launch_bridges.ps1'
)
$AllowedLiveTasks = @('Testgo-MT5-Supervisor','Testgo-MT5-Guardian','MT5Agent-NewBridge')
$RetiredTaskNames = @(
    'MT4LAB-Agent-exness','MT4LAB-Agent-ic','MT4LAB-Startup','QH-MT4-Agent-Watchdog',
    'QHCELL-Agent','QHCELL-t-m1','QHCELL-t-m2','QHCELL-t-m3','QHCELL-t-m4',
    'QHMT5-Guardian','QHMT5-Launch-Interactive','QHMT5-LaunchBridges',
    'Testgo-ExistingSlots-Supervisor','Testgo-ExistingSlots-Guardian'
)
$RetiredTaskPatterns = @('Bridge-hustle-mt5-*','QHCELL-*','QHMT5-*','QH-MT4-*','QH-Migrate-*','MT4LAB-*')
$RetiredTaskActionPattern = '(?i)(?:D:\\(?:QHMT5|QHCELL|QHBRIDGE|MT4LAB)|C:\\MT5Agent)(?:\\|(?=$)|(?=[\s"'']))'
$ExpectedTerminalPolicies = @{
    bybit = [ordered]@{
        binary_sha256='90AA76963946FEC40B79990EDCB0E74E8B015EF801703DCCE40D12CA29B75400'
        binary_bytes=121846032;version='5.0.0.6140';server_artifact='bybit-live2/servers.dat'
        server_sha256='4FB98D77251638CD1B31D2AE4DABF365AF7C3F1DDB90CC61DC7D0DA25DBF36F8';server_bytes=58312
    }
    ic = [ordered]@{
        binary_sha256='231393B603102716600C717CAD7EAABA8CD13F12DABF2DBED3EDF2B193F4FCDE'
        binary_bytes=121846064;version='5.0.0.6140';server_artifact='ic-live6/servers.dat'
        server_sha256='371E0CE7529E6F195577AEF34BFFEB1671E22A281DFFBDFBAA3904F869A15A17';server_bytes=73792
    }
}

if ([string]::IsNullOrWhiteSpace($ControlPath)) {
    $ControlPath = Join-Path $PSScriptRoot 'target-slot-map.json'
}
if ([string]::IsNullOrWhiteSpace($PayloadRoot)) {
    $PayloadRoot = $PSScriptRoot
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

function Normalize-Path([string]$Path) {
    return [IO.Path]::GetFullPath($Path).TrimEnd('\')
}

function Assert-TerminalPolicy($Control, [string]$Family) {
    if (-not $ExpectedTerminalPolicies.ContainsKey($Family)) {throw "Unknown terminal family: $Family"}
    $expected = $ExpectedTerminalPolicies[$Family]
    $property = $Control.terminal_binary_artifacts.PSObject.Properties[$Family]
    if ($null -eq $property) {throw "Terminal policy missing: $Family"}
    $actual = $property.Value
    if ([string]$actual.sha256 -ne [string]$expected.binary_sha256 -or
        [int64]$actual.bytes -ne [int64]$expected.binary_bytes -or
        [string]$actual.version -ne [string]$expected.version -or
        [string]$actual.file_description -ne 'MetaTrader 5 Client Terminal' -or
        [string]$actual.company_name -ne 'MetaQuotes Ltd.' -or
        [string]$actual.server_artifact -ne [string]$expected.server_artifact -or
        [string]$actual.server_sha256 -ne [string]$expected.server_sha256 -or
        [int64]$actual.server_bytes -ne [int64]$expected.server_bytes) {
        throw "Terminal policy mismatch: $Family"
    }
    return $actual
}

function Assert-TerminalBinaryFile([string]$Path, $Policy, [string]$Context) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if ([int64]$item.Length -ne [int64]$Policy.bytes -or
        (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash -ne [string]$Policy.sha256 -or
        [string]$item.VersionInfo.FileVersion -ne [string]$Policy.version -or
        [string]$item.VersionInfo.ProductVersion -ne [string]$Policy.version -or
        [string]$item.VersionInfo.FileDescription -ne [string]$Policy.file_description -or
        [string]$item.VersionInfo.CompanyName -ne [string]$Policy.company_name) {
        throw "Terminal binary identity mismatch: $Context"
    }
}

function Assert-ServerSeedArtifactFile([string]$Path, $Policy, [string]$Context) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if ([int64]$item.Length -ne [int64]$Policy.server_bytes -or
        (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash -ne [string]$Policy.server_sha256) {
        throw "Terminal server seed artifact identity mismatch: $Context"
    }
}

function Assert-RuntimeServerArtifactFile([string]$Path, [string]$Context) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "Runtime terminal server artifact missing: $Context"
    }
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if ($item.PSIsContainer -or
        ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 -or
        [int64]$item.Length -lt $MinRuntimeServerArtifactBytes -or
        [int64]$item.Length -gt $MaxRuntimeServerArtifactBytes) {
        throw "Runtime terminal server artifact is unsafe or implausible: $Context"
    }
}

function Get-IdentityKey([string]$Login, [string]$Server, [string]$Role) {
    return ('{0}|{1}|{2}' -f $Login.Trim().ToLowerInvariant(),
        $Server.Trim().ToLowerInvariant(), $Role.Trim().ToLowerInvariant())
}

function Get-EnvRole($Values) {
    if ($Values.Contains('BUSINESS_ROLE') -and -not [string]::IsNullOrWhiteSpace([string]$Values.BUSINESS_ROLE)) {
        return ([string]$Values.BUSINESS_ROLE).Trim().ToLowerInvariant()
    }
    if ($Values.Contains('TRADE_ENABLED') -and [string]$Values.TRADE_ENABLED -match '^(?i:0|false|no|off)$') {
        return 'quote_only'
    }
    return 'trading'
}

function Get-InstanceId {
    $token = Invoke-RestMethod -Method Put -Uri 'http://169.254.169.254/latest/api/token' `
        -Headers @{'X-aws-ec2-metadata-token-ttl-seconds'='60'} -TimeoutSec 3
    return [string](Invoke-RestMethod -Uri 'http://169.254.169.254/latest/meta-data/instance-id' `
        -Headers @{'X-aws-ec2-metadata-token'=[string]$token} -TimeoutSec 3)
}

function Assert-TargetHost {
    $ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Select-Object -ExpandProperty IPAddress)
    if ((Get-InstanceId) -ne $ExpectedTargetId -or $ExpectedTargetIp -notin $ips -or
        $env:COMPUTERNAME -ne $ExpectedTargetComputer) {
        throw 'Exact identity guard target host mismatch'
    }
}

function Assert-ControlPolicy($Control) {
    if ([string]$Control.release_id -ne $ExpectedReleaseId -or @($Control.instances).Count -ne 8 -or
        [int]$Control.new_runtime_directories -ne 0 -or [int]$Control.new_bridge_ports -ne 0) {
        throw 'Exact identity control boundary mismatch'
    }
    if ($null -eq $Control.identity_policy -or [int]$Control.identity_policy.required_owner_count -ne 1 -or
        (@($Control.identity_policy.key_fields) -join ',') -ne 'login,server,business_role') {
        throw 'Exact identity key policy mismatch'
    }
    foreach ($family in @('bybit','ic')) {[void](Assert-TerminalPolicy $Control $family)}
    if (@($Control.terminal_binary_artifacts.PSObject.Properties).Count -ne 2) {
        throw 'Unexpected terminal policy family'
    }
    if ($null -eq $Control.terminal_state_reset -or
        [string]$Control.terminal_state_reset.mode -ne 'archive_whole_paths_before_reuse' -or
        [string]$Control.terminal_state_reset.recent_history_destination -ne 'logs/migration-history-7d') {
        throw 'Terminal mutable-state reset policy mismatch'
    }
    $resetPaths = @($Control.terminal_state_reset.paths | ForEach-Object {
        ([string]$_).Replace('/','\').TrimStart('\')
    })
    if ($resetPaths.Count -ne $ExpectedTerminalStateResetPaths.Count -or
        @($resetPaths | Sort-Object -Unique).Count -ne $ExpectedTerminalStateResetPaths.Count -or
        (Compare-Object ($ExpectedTerminalStateResetPaths | Sort-Object) ($resetPaths | Sort-Object))) {
        throw 'Terminal mutable-state reset path inventory mismatch'
    }
    foreach ($relativePath in $resetPaths) {
        if ([string]::IsNullOrWhiteSpace($relativePath) -or
            [IO.Path]::IsPathRooted($relativePath) -or
            @($relativePath.Split('\') | Where-Object {$_ -eq '..'}).Count -ne 0) {
            throw "Unsafe terminal mutable-state reset path: $relativePath"
        }
    }
    $cacheExtensions = @($Control.terminal_state_reset.forbid_cache_file_copy | ForEach-Object {
        ([string]$_).ToLowerInvariant()
    })
    if ($cacheExtensions.Count -ne $ExpectedForbiddenCacheExtensions.Count -or
        @($cacheExtensions | Sort-Object -Unique).Count -ne $ExpectedForbiddenCacheExtensions.Count -or
        (Compare-Object ($ExpectedForbiddenCacheExtensions | Sort-Object) ($cacheExtensions | Sort-Object))) {
        throw 'Forbidden terminal cache extension policy mismatch'
    }

    $activeLogins = @($Control.instances | ForEach-Object {[string]$_.login} | Sort-Object)
    if (Compare-Object ($ExpectedActiveLogins | Sort-Object) $activeLogins) {
        throw 'Exact identity active login set mismatch'
    }
    $keys = @()
    foreach ($instance in $Control.instances) {
        if ([string]$instance.business_role -notin @('trading','quote_only')) {
            throw "Invalid business role: $($instance.source_name)"
        }
        if ([string]$instance.business_role -eq 'quote_only' -and [string]$instance.login -ne '2325036') {
            throw "Unexpected quote-only active identity: $($instance.login)"
        }
        $expectedServerArtifact = if ([string]$instance.family -eq 'bybit') {
            'bybit-live2/servers.dat'
        } elseif ([string]$instance.family -eq 'ic') {
            'ic-live6/servers.dat'
        } else {throw "Unknown broker family: $($instance.source_name)"}
        if ([string]$instance.required_server_artifact -ne $expectedServerArtifact) {
            throw "Broker-branded server artifact mismatch: $($instance.source_name)"
        }
        $keys += Get-IdentityKey ([string]$instance.login) ([string]$instance.server) ([string]$instance.business_role)
    }
    if (@($keys | Group-Object | Where-Object Count -ne 1).Count -ne 0) {
        throw 'Duplicate active login/server/business-role identity'
    }

    $tombstones = @($Control.identity_policy.tombstones)
    $tombstoneLogins = @($tombstones | ForEach-Object {[string]$_.login} | Sort-Object)
    if ($tombstones.Count -ne 3 -or (Compare-Object ($ExpectedTombstoneLogins | Sort-Object) $tombstoneLogins)) {
        throw 'Exact tombstone identity set mismatch'
    }
    $tombstoneKeys = @($tombstones | ForEach-Object {
        Get-IdentityKey ([string]$_.login) ([string]$_.server) ([string]$_.business_role)
    })
    if (@($keys | Where-Object {$_ -in $tombstoneKeys}).Count -ne 0) {
        throw 'Tombstone collides with an active exact identity'
    }

    $reused = @($Control.identity_policy.reused_in_place)
    $reusedLogins = @($reused | ForEach-Object {[string]$_.login} | Sort-Object)
    if ($reused.Count -ne 8 -or (Compare-Object ($ExpectedReusedLogins | Sort-Object) $reusedLogins)) {
        throw 'Exact in-place reused identity set mismatch'
    }
    foreach ($row in $reused) {
        $matches = @($Control.instances | Where-Object {
            [string]$_.login -eq [string]$row.login -and
            [string]$_.server -eq [string]$row.server -and
            [string]$_.business_role -eq [string]$row.business_role -and
            [string]$_.target_slot -eq [string]$row.target_slot
        })
        if ($matches.Count -ne 1) { throw "Reused exact identity is not canonical: $($row.login)" }
    }

    # The canonical 43 live namespace contains only the eight retained
    # identities. The three tombstones were removed by the earlier fence and
    # remain in this inventory only as explicit, fail-closed absence records.
    $preOwners = @($Control.identity_policy.pre_activation_owners)
    if ($preOwners.Count -ne 11) { throw 'Pre-activation owner inventory mismatch' }
    $comparisonPreOwners = @($preOwners | ForEach-Object {
        if ($_.disposition -eq 'reuse_in_place' -and $_.login -eq '2325036' -and
            $_.server -eq 'Bybit-Live-2' -and $_.port -eq 8886 -and
            $_.instance_dir -eq 'D:\QHMT5\instances\bysys' -and $_.business_role -eq 'quote_only' -and
            @($Control.instances | Where-Object {
                $_.login -eq '2325036' -and $_.server -eq 'Bybit-Live-2' -and $_.port -eq 8886 -and
                $_.target_slot -eq 'bysys' -and $_.business_role -eq 'trading'
            }).Count -eq 1) {
            [pscustomobject]@{login=$_.login;server=$_.server;business_role='trading';disposition=$_.disposition}
        } else { $_ }
    })
    $preOwnerKeys = @($comparisonPreOwners | ForEach-Object {
        Get-IdentityKey ([string]$_.login) ([string]$_.server) ([string]$_.business_role)
    })
    if (@($preOwnerKeys | Group-Object | Where-Object Count -ne 1).Count -ne 0) {
        throw 'Duplicate exact identity in pre-activation owner inventory'
    }
    if (@($keys | Where-Object {$_ -in $preOwnerKeys}).Count -ne 8) {
        throw 'Retained identities do not exactly overlap all eight canonical live owners'
    }
    $retiredKeys = @($preOwners | Where-Object {
        $_.disposition -eq 'already_absent_after_fenced_removal'
    } |
        ForEach-Object {Get-IdentityKey ([string]$_.login) ([string]$_.server) ([string]$_.business_role)})
    $inPlaceKeys = @($comparisonPreOwners | Where-Object {$_.disposition -eq 'reuse_in_place'} |
        ForEach-Object {Get-IdentityKey ([string]$_.login) ([string]$_.server) ([string]$_.business_role)})
    if ($retiredKeys.Count -ne 3 -or $inPlaceKeys.Count -ne 8 -or
        (Compare-Object ($keys | Sort-Object) ($inPlaceKeys | Sort-Object)) -or
        (Compare-Object ($tombstoneKeys | Sort-Object) ($retiredKeys | Sort-Object))) {
        throw 'Original Go duplicate consolidation policy mismatch'
    }
    $qhBaseline = @($Control.existing_qh_slot_baseline)
    if ($qhBaseline.Count -ne 4 -or
        (@($qhBaseline | ForEach-Object {[string]$_.slot} | Sort-Object) -join ',') -ne 's1,s2,s3,s4' -or
        @($qhBaseline | Where-Object {
            [string]$_.disposition -ne 'already_absent_after_fenced_removal'
        }).Count -ne 0) {
        throw 'Existing QHCELL slot baseline mismatch'
    }
    $retiredRuntime = @($Control.runtime_retirement.remove_after_success | ForEach-Object {Normalize-Path ([string]$_)})
    if ([string]$Control.runtime_retirement.pre_activation_state -ne
            'already_absent_after_fenced_removal' -or
        [string]$Control.runtime_retirement.archive_root_policy -ne
            'prior_fence_backup_not_owned_by_activation' -or
        $retiredRuntime.Count -ne $ExpectedRetiredRuntimePaths.Count -or
        (Compare-Object -ReferenceObject @($ExpectedRetiredRuntimePaths | ForEach-Object {Normalize-Path $_} | Sort-Object) `
            -DifferenceObject @($retiredRuntime | Sort-Object))) {
        throw 'Retired Go/QH runtime path inventory mismatch'
    }
    if ((@($Control.runtime_retirement.retired_ports | Sort-Object) -join ',') -ne
        (@($RetiredPorts | Sort-Object) -join ',')) {
        throw 'Retired Go/QH port inventory mismatch'
    }
    $configuredTaskPatterns = @($Control.runtime_retirement.retired_task_patterns |
        ForEach-Object {[string]$_} | Sort-Object)
    if ($configuredTaskPatterns.Count -ne $RetiredTaskPatterns.Count -or
        (Compare-Object @($RetiredTaskPatterns | Sort-Object) $configuredTaskPatterns)) {
        throw 'Retired Go/QH task-pattern inventory mismatch'
    }
}

function Assert-OfflinePayload($Control) {
    $agentMapPath = Join-Path $PayloadRoot 'agent-runtime-map.json'
    if (-not (Test-Path -LiteralPath $agentMapPath -PathType Leaf)) { throw 'Agent runtime map is missing' }
    $agentMap = Get-Content -LiteralPath $agentMapPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $agentRows = @($agentMap.instances.PSObject.Properties | ForEach-Object {$_.Value})
    $agentConfig = $agentMap.agent_config
    $agentDenyLogins = @($agentConfig.start_deny_logins | ForEach-Object {[string]$_} | Sort-Object)
    if ([int]$agentMap.schema_version -ne 1 -or [string]$agentMap.release_id -ne $ExpectedReleaseId -or
        $agentRows.Count -ne 8 -or [string]$agentConfig.instance_source -ne 'file' -or
        $agentConfig.allow_bridge_deploy -ne $false -or $agentConfig.auto_start_enabled -ne $false -or
        $agentConfig.backend.enabled -ne $false -or $agentConfig.database.enabled -ne $false -or
        [string]$agentConfig.backend.url -ne 'https://testadmin.hustle2026.xyz' -or
        (Compare-Object ($ExpectedTombstoneLogins | Sort-Object) $agentDenyLogins) -or
        @($agentConfig.bridge_service_ports.PSObject.Properties).Count -ne 8 -or
        @($agentConfig.bridge_service_dirs.PSObject.Properties).Count -ne 8) {
        throw 'Agent fixed-slot ownership policy mismatch'
    }
    $agentSourcePath = Join-Path $PayloadRoot 'Testgo-MT5Agent-main_v3.py'
    if (-not (Test-Path -LiteralPath $agentSourcePath -PathType Leaf)) { throw 'Agent source is missing' }
    $agentSource = Get-Content -LiteralPath $agentSourcePath -Raw -Encoding UTF8
    foreach ($pattern in @(
        'Unknown bridge service on fixed-slot host',
        'Dynamic bridge deployment is disabled on this host',
        'Dynamic bridge deletion is disabled on this host'
    )) {
        if (-not $agentSource.Contains($pattern)) { throw "Agent fixed-slot gate missing: $pattern" }
    }

    foreach ($family in @('bybit','ic')) {
        $policy = Assert-TerminalPolicy $Control $family
        $binaryPath = Join-Path $PayloadRoot ([string]$policy.path).Replace('/','\')
        $serverPath = Join-Path $PayloadRoot ('terminal-config\' + ([string]$policy.server_artifact).Replace('/','\'))
        Assert-TerminalBinaryFile $binaryPath $policy "offline/$family"
        Assert-ServerSeedArtifactFile $serverPath $policy "offline/$family"
    }

    foreach ($instance in $Control.instances) {
        $envPath = Join-Path $PayloadRoot ("instances\{0}\.env" -f [string]$instance.source_name)
        if (-not (Test-Path -LiteralPath $envPath -PathType Leaf)) { throw "Payload env missing: $($instance.source_name)" }
        $values = Read-Env $envPath
        if ([string]$values.MT5_LOGIN -ne [string]$instance.login -or
            [string]$values.MT5_SERVER -ne [string]$instance.server -or
            [string]$values.MT5_PATH -ne [string]$instance.terminal_path -or
            [int]$values.SERVICE_PORT -ne [int]$instance.port -or
            [string]$values.INSTANCE_NAME -ne [string]$instance.service_name -or
            (Get-EnvRole $values) -ne [string]$instance.business_role) {
            throw "Payload exact identity mismatch: $($instance.source_name)"
        }
        if ([string]$instance.business_role -eq 'quote_only' -and [string]$values.TRADE_ENABLED -ne '0') {
            throw "Payload quote-only gate mismatch: $($instance.source_name)"
        }
        if ([string]$instance.business_role -eq 'trading' -and [string]$values.TRADE_ENABLED -ne '1') {
            throw "Payload trading gate mismatch: $($instance.source_name)"
        }
        if ([string]$values.MT5_PORTABLE -ne '1') {
            throw "Payload portable mode mismatch: $($instance.source_name)"
        }
        $mainPath = Join-Path $PayloadRoot ("instances\{0}\app\main.py" -f [string]$instance.source_name)
        $mainSource = Get-Content -LiteralPath $mainPath -Raw -Encoding UTF8
        $initializeCalls = @([regex]::Matches($mainSource, 'mt5\.initialize\s*\(')).Count
        $portableCalls = @([regex]::Matches($mainSource, 'portable\s*=\s*MT5_PORTABLE')).Count
        if ($initializeCalls -eq 0 -or $initializeCalls -ne $portableCalls -or
            $mainSource -notmatch 'MT5_PORTABLE\s*=\s*os\.getenv\(') {
            throw "Every MT5 initialize call must bind portable mode: $($instance.source_name)"
        }
        $agentRowsForIdentity = @($agentRows | Where-Object {
            [string]$_.account -eq [string]$instance.login -and
            [string]$_.server -eq [string]$instance.server -and
            [string]$_.business_role -eq [string]$instance.business_role -and
            (Normalize-Path ([string]$_.bridge_dir)) -eq (Normalize-Path ([string]$instance.instance_dir)) -and
            (Normalize-Path ([string]$_.path)) -eq (Normalize-Path ([string]$instance.terminal_path)) -and
            $_.portable -eq $true -and
            [int]$_.bridge_port -eq [int]$instance.port
        })
        if ($agentRowsForIdentity.Count -ne 1) {
            throw "Agent exact identity mismatch: $($instance.source_name)"
        }
        $service = [string]$instance.service_name
        $portProperty = $agentConfig.bridge_service_ports.PSObject.Properties[$service]
        $dirProperty = $agentConfig.bridge_service_dirs.PSObject.Properties[$service]
        if ($null -eq $portProperty -or $null -eq $dirProperty -or
            [int]$portProperty.Value -ne [int]$instance.port -or
            (Normalize-Path ([string]$dirProperty.Value)) -ne (Normalize-Path ([string]$instance.instance_dir))) {
            throw "Agent fixed-slot service mapping mismatch: $($instance.source_name)"
        }
    }
}

function Get-RuntimeEnvRows {
    $files = @()
    foreach ($root in @('D:\QHMT5\instances','D:\QHCELL\pool','D:\QHBRIDGE','D:\MT4LAB')) {
        if (Test-Path -LiteralPath $root -PathType Container) {
            $files += @(Get-ChildItem -LiteralPath $root -Filter '.env' -File -Recurse -Force -ErrorAction Stop)
        }
    }
    $rows = foreach ($file in $files) {
        $values = Read-Env $file.FullName
        if (-not $values.Contains('MT5_LOGIN') -or -not $values.Contains('MT5_SERVER')) { continue }
        [pscustomobject]@{
            env_path = Normalize-Path $file.FullName
            instance_dir = Normalize-Path $file.DirectoryName
            login = [string]$values.MT5_LOGIN
            server = [string]$values.MT5_SERVER
            business_role = Get-EnvRole $values
            port = if ($values.Contains('SERVICE_PORT')) {[int]$values.SERVICE_PORT} else {0}
            service_name = if ($values.Contains('INSTANCE_NAME')) {[string]$values.INSTANCE_NAME} else {''}
            has_inline_secret_key = ($values.Contains('API_KEY') -or $values.Contains('MT5_PASSWORD'))
        }
    }
    return @($rows)
}

function Test-ProcessInTree($Process, [int]$RootPid, $ProcessesByPid) {
    $cursor = $Process
    for ($depth = 0; $depth -lt 32 -and $null -ne $cursor; $depth++) {
        if ([int]$cursor.ProcessId -eq $RootPid) { return $true }
        $parentId = [int]$cursor.ParentProcessId
        if ($parentId -le 0 -or -not $ProcessesByPid.ContainsKey($parentId)) { break }
        $cursor = $ProcessesByPid[$parentId]
    }
    return $false
}

function Assert-BridgeProcessTree($Instance, $AllProcesses) {
    $pidPath = Join-Path ([string]$Instance.instance_dir) 'bridge.pid'
    if (-not (Test-Path -LiteralPath $pidPath -PathType Leaf)) {
        throw "Live bridge PID file missing: $($Instance.source_name)"
    }
    $pidItem = Get-Item -LiteralPath $pidPath -Force
    if (($pidItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Live bridge PID file is a reparse point: $($Instance.source_name)"
    }
    $pidText = (Get-Content -LiteralPath $pidPath -Raw -Encoding ASCII).Trim()
    $rootPid = 0
    if ($pidText -notmatch '^\d+$' -or -not [int]::TryParse($pidText,[ref]$rootPid) -or $rootPid -le 0) {
        throw "Live bridge PID file is invalid: $($Instance.source_name)"
    }

    $processesByPid = @{}
    foreach ($process in $AllProcesses) { $processesByPid[[int]$process.ProcessId] = $process }
    $root = @($AllProcesses | Where-Object {[int]$_.ProcessId -eq $rootPid})
    $portPattern = '(?i)--port\s+' + [regex]::Escape([string]$Instance.port) + '(?:\s|$)'
    if ($root.Count -ne 1 -or [string]$root[0].Name -ne 'python.exe' -or
        [string]::IsNullOrWhiteSpace([string]$root[0].ExecutablePath) -or
        (Normalize-Path ([string]$root[0].ExecutablePath)) -ne (Normalize-Path ([string]$Instance.python_path)) -or
        [string]$root[0].CommandLine -notmatch $portPattern) {
        throw "Live bridge PID root mismatch: $($Instance.source_name)"
    }

    $bridgeProcesses = @($AllProcesses | Where-Object {
        [string]$_.Name -eq 'python.exe' -and [string]$_.CommandLine -match $portPattern
    })
    if ($bridgeProcesses.Count -lt 1 -or
        @($bridgeProcesses | Where-Object {-not (Test-ProcessInTree $_ $rootPid $processesByPid)}).Count -ne 0) {
        throw "Live bridge has a foreign process outside its PID tree: $($Instance.source_name)"
    }
    $treePids = @($AllProcesses | Where-Object {
        Test-ProcessInTree $_ $rootPid $processesByPid
    } | ForEach-Object {[int]$_.ProcessId})
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort ([int]$Instance.port) -ErrorAction SilentlyContinue)
    if ($listeners.Count -ne 1 -or [int]$listeners[0].OwningProcess -notin $treePids) {
        throw "Live bridge/listener process-tree mismatch: $($Instance.source_name)"
    }
    return $treePids
}

function Assert-AgentProcessTree($AllProcesses) {
    $processesByPid = @{}
    foreach ($process in $AllProcesses) { $processesByPid[[int]$process.ProcessId] = $process }
    $agentPattern = '(?i)(?:^|[\s\"])(?:C:\\MT5Agent\\main_v3\.py)(?:[\s\"]|$)'
    $agentProcesses = @($AllProcesses | Where-Object {
        [string]$_.Name -eq 'python.exe' -and [string]$_.CommandLine -match $agentPattern
    })
    $agentRoots = @($agentProcesses | Where-Object {
        $parentId = [int]$_.ParentProcessId
        -not @($agentProcesses | Where-Object {[int]$_.ProcessId -eq $parentId}).Count
    })
    if ($agentProcesses.Count -lt 1 -or $agentRoots.Count -ne 1) {
        throw "Agent process-tree owner mismatch: processes=$($agentProcesses.Count),roots=$($agentRoots.Count)"
    }
    $rootPid = [int]$agentRoots[0].ProcessId
    if (@($agentProcesses | Where-Object {-not (Test-ProcessInTree $_ $rootPid $processesByPid)}).Count -ne 0) {
        throw 'Agent main_v3 process escaped its canonical process tree'
    }
    $treePids = @($AllProcesses | Where-Object {
        Test-ProcessInTree $_ $rootPid $processesByPid
    } | ForEach-Object {[int]$_.ProcessId})
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort 8765 -ErrorAction SilentlyContinue)
    if ($listeners.Count -ne 1 -or [int]$listeners[0].OwningProcess -notin $treePids) {
        throw 'Agent 8765 listener is not uniquely owned by the canonical main_v3 process tree'
    }
    return $treePids
}

function Get-ActionText($Task) {
    return (($Task.Actions | ForEach-Object {
        $execute = if ($_.PSObject.Properties['Execute']) { [string]$_.Execute } else { '' }
        $arguments = if ($_.PSObject.Properties['Arguments']) { [string]$_.Arguments } else { '' }
        $workingDirectory = if ($_.PSObject.Properties['WorkingDirectory']) { [string]$_.WorkingDirectory } else { '' }
        "$execute $arguments $workingDirectory"
    }) -join ' ')
}

function Get-RelevantUnsafeTasks {
    return @(Get-ScheduledTask -ErrorAction Stop | Where-Object {
        $actions = Get-ActionText $_
        $taskName = [string]$_.TaskName
        $relevant = $_.TaskName -in ($AllowedLiveTasks + $RetiredTaskNames) -or
            @($RetiredTaskPatterns | Where-Object {$taskName -like $_}).Count -gt 0 -or
            $actions -match $RetiredTaskActionPattern
        $relevant -and ([bool]$_.Settings.Enabled -or [string]$_.State -eq 'Running') -and
            $_.TaskName -notin $AllowedLiveTasks
    })
}

function Get-RetiredTaskRegistrations {
    return @(Get-ScheduledTask -ErrorAction Stop | Where-Object {
        $actions = Get-ActionText $_
        $taskName = [string]$_.TaskName
        $taskName -notin $AllowedLiveTasks -and (
            $taskName -in $RetiredTaskNames -or
            @($RetiredTaskPatterns | Where-Object {$taskName -like $_}).Count -gt 0 -or
            $actions -match $RetiredTaskActionPattern
        )
    })
}

function Get-RelevantRuntimeServices {
    $rows = foreach ($service in @(Get-CimInstance Win32_Service -ErrorAction Stop)) {
        $text = @([string]$service.Name,[string]$service.DisplayName,[string]$service.PathName)
        $parametersPath = "Registry::HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Services\$($service.Name)\Parameters"
        $parameters = Get-ItemProperty -LiteralPath $parametersPath -ErrorAction SilentlyContinue
        if ($null -ne $parameters) {
            foreach ($name in @('Application','AppDirectory','AppParameters')) {
                $property = $parameters.PSObject.Properties[$name]
                if ($null -ne $property) { $text += [string]$property.Value }
            }
        }
        $runtimeText = $text -join ' '
        if ([string]$service.Name -match '(?i)^(?:hustle-mt5-|MT5WindowsAgent$|MT5Agent|QH|MT4LAB|Bridge-hustle-mt5-)' -or
            $runtimeText -match '(?i)(?:^|[\s"''])(?:D:\\(?:QHMT5|QHCELL|QHBRIDGE|MT4LAB)\\|C:\\MT5Agent\\)') {
            $service
        }
    }
    return @($rows)
}

function Assert-FencedRuntime {
    $ports = $ControlledPorts + $RetiredPorts
    $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object {[int]$_.LocalPort -in $ports})
    $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
        if ([int]$_.ProcessId -eq $PID) { return $false }
        $command = [string]$_.CommandLine
        $path = [string]$_.ExecutablePath
        [string]$_.Name -in @('terminal.exe','terminal64.exe') -or
        $command -match '(?i)C:\\MT5Agent\\.*main_v3\.py|D:\\(QHMT5|QHCELL|QHBRIDGE|MT4LAB)\\' -or
        $path -match '(?i)^D:\\(QHMT5|QHCELL|QHBRIDGE|MT4LAB)\\.*terminal(?:64)?\.exe$'
    })
    $unsafeTasks = @(Get-ScheduledTask -ErrorAction Stop | Where-Object {
        $actions = Get-ActionText $_
        $taskName = [string]$_.TaskName
        ($_.TaskName -in ($AllowedLiveTasks + $RetiredTaskNames) -or
            @($RetiredTaskPatterns | Where-Object {$taskName -like $_}).Count -gt 0 -or
            $actions -match $RetiredTaskActionPattern) -and
        ([bool]$_.Settings.Enabled -or [string]$_.State -eq 'Running')
    })
    $services = @(Get-RelevantRuntimeServices | Where-Object {
        [string]$_.State -ne 'Stopped' -or [string]$_.StartMode -ne 'Disabled' -or [int]$_.ProcessId -ne 0
    })
    if ($listeners.Count -ne 0 -or $processes.Count -ne 0 -or $unsafeTasks.Count -ne 0 -or
        $services.Count -ne 0) {
        throw "Target is not fenced: listeners=$($listeners.Count),processes=$($processes.Count),tasks=$($unsafeTasks.Count),services=$($services.Count)"
    }
}

function Assert-ExistingSlotPaths($Control) {
    foreach ($instance in $Control.instances) {
        foreach ($directory in @(
            [string]$instance.instance_dir,
            (Split-Path -Parent ([string]$instance.terminal_path))
        )) {
            if (-not (Test-Path -LiteralPath $directory -PathType Container)) {
                throw "Existing-slot directory is absent: $directory"
            }
        }
        foreach ($file in @([string]$instance.terminal_path,[string]$instance.python_path)) {
            if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
                throw "Existing-slot executable is absent: $file"
            }
        }
    }

    foreach ($slot in @($Control.existing_qh_slot_baseline)) {
        if ([string]$slot.disposition -ne 'already_absent_after_fenced_removal') {
            throw "Unexpected QHCELL disposition: $($slot.slot)"
        }
        foreach ($path in @(
            [string]$slot.top_level_dir,
            [string]$slot.terminal_path,
            (Join-Path ([string]$slot.top_level_dir) 'inst\.env')
        )) {
            if (Test-Path -LiteralPath $path) {
                throw "Fenced QHCELL path was recreated unexpectedly: $path"
            }
        }
    }
}

function Assert-PreActivationOwners($Control) {
    Assert-FencedRuntime
    Assert-ExistingSlotPaths $Control
    $runtimeRows = @(Get-RuntimeEnvRows)
    $protectedLogins = $ExpectedActiveLogins + $ExpectedTombstoneLogins
    $protectedRows = @($runtimeRows | Where-Object {$_.login -in $protectedLogins})
    $expectedOwners = @($Control.identity_policy.pre_activation_owners)
    if ($expectedOwners.Count -ne 11) { throw 'Pre-activation owner inventory mismatch' }
    $liveOwners = @($expectedOwners | Where-Object {$_.disposition -eq 'reuse_in_place'})
    $absentOwners = @($expectedOwners | Where-Object {
        $_.disposition -eq 'already_absent_after_fenced_removal'
    })
    if ($liveOwners.Count -ne 8 -or $absentOwners.Count -ne 3) {
        throw 'Pre-activation retained/absent owner partition mismatch'
    }
    foreach ($owner in $liveOwners) {
        $expectedEnv = Normalize-Path (Join-Path ([string]$owner.instance_dir) '.env')
        $matches = @($protectedRows | Where-Object {
            $_.env_path -eq $expectedEnv -and $_.login -eq [string]$owner.login -and
            $_.server -eq [string]$owner.server -and
            $_.business_role -eq [string]$owner.business_role -and
            [int]$_.port -eq [int]$owner.port
        })
        if ($matches.Count -ne 1) { throw "Pre-activation owner mismatch: $($owner.login) at $expectedEnv" }
    }
    foreach ($owner in $absentOwners) {
        if (Test-Path -LiteralPath ([string]$owner.instance_dir)) {
            throw "Retired pre-activation owner path reappeared: $($owner.instance_dir)"
        }
        if (@($protectedRows | Where-Object {$_.login -eq [string]$owner.login}).Count -ne 0) {
            throw "Retired pre-activation identity reappeared: $($owner.login)"
        }
    }
    if ($protectedRows.Count -ne $liveOwners.Count) {
        throw "Unexpected duplicate protected runtime identity: found=$($protectedRows.Count),expected=$($liveOwners.Count)"
    }
    foreach ($path in $ExpectedRetiredRuntimePaths) {
        if (Test-Path -LiteralPath $path) {
            throw "Previously fenced Go/QH runtime path reappeared: $path"
        }
    }
}

function Assert-AgentLiveMap($Control) {
    $instancesPath = 'C:\MT5Agent\instances.json'
    $configPath = 'C:\MT5Agent\config.json'
    foreach ($path in @($instancesPath,$configPath)) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Agent live file missing: $path" }
    }
    $agentInstancesObject = Get-Content -LiteralPath $instancesPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $agentRows = @($agentInstancesObject.PSObject.Properties | ForEach-Object {$_.Value})
    $agentConfig = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $denyLogins = @($agentConfig.start_deny_logins | ForEach-Object {[string]$_} | Sort-Object)
    if ($agentRows.Count -ne 8 -or [string]$agentConfig.instance_source -ne 'file' -or
        $agentConfig.allow_bridge_deploy -ne $false -or $agentConfig.auto_start_enabled -ne $false -or
        @($agentConfig.bridge_service_ports.PSObject.Properties).Count -ne 8 -or
        @($agentConfig.bridge_service_dirs.PSObject.Properties).Count -ne 8 -or
        (Compare-Object ($ExpectedTombstoneLogins | Sort-Object) $denyLogins)) {
        throw 'Agent live ownership policy mismatch'
    }
    foreach ($instance in $Control.instances) {
        $matches = @($agentRows | Where-Object {
            [string]$_.account -eq [string]$instance.login -and
            [string]$_.server -eq [string]$instance.server -and
            [string]$_.business_role -eq [string]$instance.business_role -and
            (Normalize-Path ([string]$_.bridge_dir)) -eq (Normalize-Path ([string]$instance.instance_dir)) -and
            (Normalize-Path ([string]$_.path)) -eq (Normalize-Path ([string]$instance.terminal_path)) -and
            $_.portable -eq $true -and
            [int]$_.bridge_port -eq [int]$instance.port
        })
        if ($matches.Count -ne 1) { throw "Agent live exact identity mismatch: $($instance.source_name)" }
        $service = [string]$instance.service_name
        $portProperty = $agentConfig.bridge_service_ports.PSObject.Properties[$service]
        $dirProperty = $agentConfig.bridge_service_dirs.PSObject.Properties[$service]
        if ($null -eq $portProperty -or $null -eq $dirProperty -or
            [int]$portProperty.Value -ne [int]$instance.port -or
            (Normalize-Path ([string]$dirProperty.Value)) -ne (Normalize-Path ([string]$instance.instance_dir))) {
            throw "Agent live fixed-slot mapping mismatch: $($instance.source_name)"
        }
    }
}

function Get-OneLiveTask([string]$Name) {
    $tasks = @(Get-ScheduledTask -TaskName $Name -ErrorAction Stop)
    if ($tasks.Count -ne 1 -or [string]$tasks[0].TaskPath -ne '\' -or
        -not [bool]$tasks[0].Settings.Enabled) {
        throw "Required owner task is not unique, root-scoped, and enabled: $Name"
    }
    return $tasks[0]
}

function Assert-LiveTaskOwners {
    $supervisor = Get-OneLiveTask 'Testgo-MT5-Supervisor'
    $guardian = Get-OneLiveTask 'Testgo-MT5-Guardian'
    $agent = Get-OneLiveTask 'MT5Agent-NewBridge'
    $supervisorAction = Get-ActionText $supervisor
    $guardianAction = Get-ActionText $guardian
    $agentAction = Get-ActionText $agent
    if ([string]$supervisor.State -ne 'Running' -or
        [string]$supervisor.Principal.LogonType -notin @('Interactive','InteractiveToken') -or
        $supervisorAction -notmatch '(?i)^powershell\.exe -NoProfile -ExecutionPolicy Bypass -File D:\\QHMT5\\supervisor\.ps1 D:\\QHMT5\s*$') {
        throw 'Interactive Supervisor task is not the canonical live owner'
    }
    if ($guardianAction -notmatch '(?i)^powershell\.exe -NoProfile -ExecutionPolicy Bypass -File D:\\QHMT5\\guardian\.ps1\s*$' -or
        [string]$guardian.Principal.UserId -notin @('SYSTEM','S-1-5-18')) {
        throw 'Guardian task is not the canonical SYSTEM owner'
    }
    if ([string]$agent.State -ne 'Running' -or
        [string]$agent.Principal.UserId -notin @('SYSTEM','S-1-5-18') -or
        $agentAction -notmatch '(?i)^C:\\Windows\\System32\\cmd\.exe /d /s /c ""C:\\MT5Agent\\Start-MT5Agent-System\.cmd"" C:\\MT5Agent\s*$') {
        throw 'SYSTEM Agent task is not the canonical live owner'
    }
}

function Assert-LiveOwners($Control) {
    foreach ($path in $ExpectedRetiredRuntimePaths) {
        if (Test-Path -LiteralPath $path) {
            throw "Retired Go/QH runtime path remains live: $path"
        }
    }
    $runtimeRows = @(Get-RuntimeEnvRows)
    if ($runtimeRows.Count -ne 8 -or @($runtimeRows | Where-Object {$_.has_inline_secret_key}).Count -ne 0) {
        throw "Live runtime env inventory mismatch: found=$($runtimeRows.Count),expected=8"
    }
    foreach ($tombstone in $ExpectedTombstoneLogins) {
        if (@($runtimeRows | Where-Object {$_.login -eq $tombstone}).Count -ne 0) {
            throw "Tombstoned login remains in active runtime namespace: $tombstone"
        }
    }
    foreach ($instance in $Control.instances) {
        $expectedEnv = Normalize-Path (Join-Path ([string]$instance.instance_dir) '.env')
        $matches = @($runtimeRows | Where-Object {
            $_.login -eq [string]$instance.login -and $_.server -eq [string]$instance.server -and
            $_.business_role -eq [string]$instance.business_role
        })
        if ($matches.Count -ne 1 -or $matches[0].env_path -ne $expectedEnv -or
            [int]$matches[0].port -ne [int]$instance.port) {
            throw "Live exact identity does not have one canonical env owner: $($instance.source_name)"
        }
    }

    $legacyTerminals = @(Get-CimInstance Win32_Process -Filter "Name='terminal.exe'" -ErrorAction Stop)
    if ($legacyTerminals.Count -ne 0) { throw "Retired MT4 terminal owners remain live: $($legacyTerminals.Count)" }
    $terminals = @(Get-CimInstance Win32_Process -Filter "Name='terminal64.exe'" -ErrorAction Stop)
    if ($terminals.Count -ne 8) { throw "Live terminal owner count mismatch: $($terminals.Count)" }
    foreach ($instance in $Control.instances) {
        $expectedPath = Normalize-Path ([string]$instance.terminal_path)
        $matches = @($terminals | Where-Object {
            -not [string]::IsNullOrWhiteSpace([string]$_.ExecutablePath) -and
            (Normalize-Path ([string]$_.ExecutablePath)) -eq $expectedPath
        })
        if ($matches.Count -ne 1 -or [string]$matches[0].CommandLine -notmatch '(?i)(?:^|\s)/portable(?:\s|$)') {
            throw "Live portable terminal owner mismatch: $($instance.source_name)"
        }
        $policy = Assert-TerminalPolicy $Control ([string]$instance.family)
        if ([string]$instance.required_terminal_sha256 -ne [string]$policy.sha256 -or
            [string]$instance.required_server_artifact -ne [string]$policy.server_artifact) {
            throw "Live terminal family binding mismatch: $($instance.source_name)"
        }
        Assert-TerminalBinaryFile ([string]$instance.terminal_path) $policy "live/$($instance.source_name)"
        Assert-RuntimeServerArtifactFile `
            (Join-Path (Split-Path -Parent ([string]$instance.terminal_path)) 'Config\servers.dat') `
            "live/$($instance.source_name)"
    }

    $allProcesses = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    $allowedRuntimePids = @()
    foreach ($instance in $Control.instances) {
        $allowedRuntimePids += @(Assert-BridgeProcessTree $instance $allProcesses)
    }
    $allowedRuntimePids += @(Assert-AgentProcessTree $allProcesses)
    $allowedRuntimePids = @($allowedRuntimePids | Sort-Object -Unique)
    $foreignRuntimeProcesses = @($allProcesses | Where-Object {
        [string]$_.Name -eq 'python.exe' -and
        ([string]$_.CommandLine -match '(?i)D:\\(QHMT5|QHCELL|QHBRIDGE|MT4LAB)\\|C:\\MT5Agent\\' -or
         [string]$_.ExecutablePath -match '(?i)^D:\\(QHMT5|QHCELL|QHBRIDGE|MT4LAB)\\') -and
        [int]$_.ProcessId -notin $allowedRuntimePids
    })
    if ($foreignRuntimeProcesses.Count -ne 0) {
        throw "Unexpected runtime Python owners remain live: $($foreignRuntimeProcesses.Count)"
    }
    $retiredConnections = @(Get-NetTCPConnection -ErrorAction Stop | Where-Object {
        [string]$_.State -notin @('Closed','TimeWait','DeleteTCB') -and
        ([int]$_.LocalPort -in $RetiredPorts -or [int]$_.RemotePort -in $RetiredPorts)
    })
    if ($retiredConnections.Count -ne 0) {
        throw "Retired bridge ports retain nonterminal TCP connections: $($retiredConnections.Count)"
    }
    $retiredTaskRegistrations = @(Get-RetiredTaskRegistrations)
    if ($retiredTaskRegistrations.Count -ne 0) {
        throw "Retired Go/QH task registrations remain: $($retiredTaskRegistrations.Count)"
    }
    $unsafeTasks = @(Get-RelevantUnsafeTasks)
    if ($unsafeTasks.Count -ne 0) { throw "Unexpected enabled runtime tasks: $($unsafeTasks.Count)" }
    $services = @(Get-RelevantRuntimeServices | Where-Object {
        [string]$_.State -ne 'Stopped' -or [string]$_.StartMode -ne 'Disabled' -or [int]$_.ProcessId -ne 0
    })
    if ($services.Count -ne 0) { throw "Unsafe SCM runtime services: $($services.Count)" }
    Assert-LiveTaskOwners
    Assert-AgentLiveMap $Control
}

if (-not (Test-Path -LiteralPath $ControlPath -PathType Leaf)) { throw "Control map missing: $ControlPath" }
$control = Get-Content -LiteralPath $ControlPath -Raw -Encoding UTF8 | ConvertFrom-Json
Assert-ControlPolicy $control

switch ($Phase) {
    'Offline' { Assert-OfflinePayload $control }
    'PreActivation' { Assert-TargetHost; Assert-PreActivationOwners $control }
    'Live' { Assert-TargetHost; Assert-LiveOwners $control }
    'Fenced' { Assert-TargetHost; Assert-FencedRuntime }
}

[ordered]@{
    status='exact_identity_validated'
    phase=$Phase
    release_id=$ExpectedReleaseId
    active_identities=8
    quote_only=@($control.instances | Where-Object business_role -eq quote_only | Select-Object -ExpandProperty login)
    trading=@($control.instances | Where-Object business_role -eq trading | Select-Object -ExpandProperty login)
    reused_in_place=$ExpectedReusedLogins
    tombstones=$ExpectedTombstoneLogins
    runtime_server_artifact_policy='mutable_after_start_api_bound'
} | ConvertTo-Json -Depth 5 -Compress
