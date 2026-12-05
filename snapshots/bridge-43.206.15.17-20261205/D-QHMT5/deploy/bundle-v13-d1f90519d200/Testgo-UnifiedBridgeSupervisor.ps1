[CmdletBinding()]
param(
    [switch]$Once,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$Root = 'D:\QHMT5'
$ControlPath = Join-Path $Root 'control\testgo-instances.json'
$LogPath = Join-Path $Root 'logs\testgo-supervisor.log'
$HoldDir = Join-Path $Root 'holds'

$instances = @(
    [ordered]@{ name='by01';     family='bybit'; port=8001; login='2163899';  server='Bybit-Live-3';       auto_restart=$false },
    [ordered]@{ name='by02';     family='bybit'; port=8002; login='6380983';  server='Bybit-Live-2';       auto_restart=$true  },
    [ordered]@{ name='by03';     family='bybit'; port=8003; login='3971962';  server='Bybit-Live-2';       auto_restart=$true  },
    [ordered]@{ name='ic01';     family='ic';    port=8021; login='15016910'; server='ICMarketsSC-MT5-6'; auto_restart=$false },
    [ordered]@{ name='ic02';     family='ic';    port=8022; login='15021108'; server='ICMarketsSC-MT5-6'; auto_restart=$true  },
    [ordered]@{ name='ic03';     family='ic';    port=8023; login='15022679'; server='ICMarketsSC-MT5-6'; auto_restart=$true  },
    [ordered]@{ name='ic02-0';   family='ic';    port=8024; login='15017157'; server='ICMarketsSC-MT5-6'; auto_restart=$true  },
    [ordered]@{ name='ic03-0';   family='ic';    port=8025; login='15018228'; server='ICMarketsSC-MT5-6'; auto_restart=$true  },
    [ordered]@{ name='bysys';    family='bybit'; port=8886; login='2325036';  server='Bybit-Live-2';       auto_restart=$true  },
    [ordered]@{ name='icsysnew'; family='ic';    port=8887; login='15018846'; server='ICMarketsSC-MT5-6'; auto_restart=$true  },
    [ordered]@{ name='icsys';    family='ic';    port=8888; login='15015331'; server='ICMarketsSC-MT5-6'; auto_restart=$false }
)

function Write-Log([string]$Message) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') $Message"
    if ($DryRun) {
        Write-Verbose $line
        return
    }
    Add-Content -LiteralPath $LogPath -Value $line -Encoding UTF8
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

function Get-InstanceDir($Instance) {
    Join-Path $Root ("instances\{0}" -f $Instance.name)
}

function Get-PythonPath($Instance) {
    Join-Path $Root ("runtime\releases\v1\venv-{0}\Scripts\python.exe" -f $Instance.family)
}

function Get-PidPath($Instance) {
    Join-Path (Get-InstanceDir $Instance) 'bridge.pid'
}

function Get-Listener([int]$Port) {
    @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

function Get-ExpectedRelease($Instance) {
    $row = @($script:releaseManifest.instances | Where-Object { $_.name -eq $Instance.name })
    if ($row.Count -ne 1) { throw "Control manifest identity missing/duplicate: $($Instance.name)" }
    return $row[0]
}

function Assert-InstanceIdentity($Instance) {
    $dir = Get-InstanceDir $Instance
    $envPath = Join-Path $dir '.env'
    $mainPath = Join-Path $dir 'app\main.py'
    $terminalPath = Join-Path $Root ("terminals\{0}\terminal64.exe" -f $Instance.name)
    $pythonPath = Get-PythonPath $Instance
    foreach ($path in @($envPath, $mainPath, $terminalPath, $pythonPath)) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Required file missing: $path" }
    }

    $envValues = Read-Env $envPath
    if ([string]$envValues.MT5_LOGIN -ne [string]$Instance.login -or
        [string]$envValues.MT5_SERVER -ne [string]$Instance.server -or
        [int]$envValues.SERVICE_PORT -ne [int]$Instance.port -or
        [string]$envValues.MT5_PATH -ne $terminalPath) {
        throw "Instance identity mismatch: $($Instance.name)"
    }
    if (-not $envValues.API_KEY) { throw "API key missing: $($Instance.name)" }

    $release = Get-ExpectedRelease $Instance
    $actualSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $mainPath).Hash
    if ($actualSha -ne [string]$release.main_sha256) {
        throw "Bridge SHA mismatch: $($Instance.name)"
    }
}

function Get-BridgeProcesses($Instance) {
    @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            [string]$_.CommandLine -match ('(?i)--port\s+' + [regex]::Escape([string]$Instance.port) + '(?:\s|$)')
        })
}

function Get-ManagedBridgeProcesses($Instance) {
    $pidPath = Get-PidPath $Instance
    if (-not (Test-Path -LiteralPath $pidPath -PathType Leaf)) { return @() }
    $managedPid = 0
    if (-not [int]::TryParse((Get-Content -LiteralPath $pidPath -Raw).Trim(), [ref]$managedPid)) { return @() }
    $processes = @(Get-BridgeProcesses $Instance)
    $root = @($processes | Where-Object { [int]$_.ProcessId -eq $managedPid })
    if ($root.Count -ne 1 -or [string]$root[0].ExecutablePath -ne (Get-PythonPath $Instance)) { return @() }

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

function Test-Held($Instance) {
    Test-Path -LiteralPath (Join-Path $HoldDir ("{0}.hold" -f $Instance.name)) -PathType Leaf
}

function Test-Healthy($Instance) {
    try {
        Assert-InstanceIdentity $Instance
        $envValues = Read-Env (Join-Path (Get-InstanceDir $Instance) '.env')
        $headers = @{'X-API-Key'=[string]$envValues.API_KEY}
        $health = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/health" -f $Instance.port) -TimeoutSec 4
        if ($health.mt5 -ne $true -and $health.healthy -ne $true) { return $false }
        $account = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/mt5/account/info" -f $Instance.port) -Headers $headers -TimeoutSec 4
        $reportedLogin = if ($account.login) { [string]$account.login } else { [string]$account.account }
        return ($reportedLogin -eq [string]$Instance.login -and [string]$account.server -eq [string]$Instance.server)
    } catch {
        return $false
    }
}

function Start-Bridge($Instance) {
    if (-not $Instance.auto_restart) {
        Write-Log "policy-refuse-start name=$($Instance.name) port=$($Instance.port)"
        return $false
    }
    if (Test-Held $Instance) {
        Write-Log "held-skip-start name=$($Instance.name) port=$($Instance.port)"
        return $false
    }
    Assert-InstanceIdentity $Instance
    if ((Get-Listener $Instance.port).Count -gt 0) {
        Write-Log "occupied-refuse-start name=$($Instance.name) port=$($Instance.port)"
        return $false
    }
    if (@(Get-BridgeProcesses $Instance).Count -gt 0) {
        Write-Log "orphan-process-refuse-start name=$($Instance.name) port=$($Instance.port)"
        return $false
    }
    if ($DryRun) {
        Write-Log "dry-run start name=$($Instance.name) port=$($Instance.port)"
        return $true
    }

    $dir = Get-InstanceDir $Instance
    $logs = Join-Path $dir 'logs'
    New-Item -ItemType Directory -Force -Path $logs | Out-Null
    $process = Start-Process -FilePath (Get-PythonPath $Instance) -ArgumentList @(
        '-m','uvicorn','app.main:app','--host','0.0.0.0','--port',[string]$Instance.port,
        '--timeout-keep-alive','3','--limit-concurrency','128','--timeout-graceful-shutdown','15'
    ) -WorkingDirectory $dir -RedirectStandardOutput (Join-Path $logs 'bridge.out.log') `
        -RedirectStandardError (Join-Path $logs 'bridge.err.log') -WindowStyle Hidden -PassThru
    try { $process.PriorityClass = [System.Diagnostics.ProcessPriorityClass]::BelowNormal } catch {}
    Set-Content -LiteralPath (Get-PidPath $Instance) -Value ([string]$process.Id) -Encoding ASCII
    Write-Log "started name=$($Instance.name) port=$($Instance.port) pid=$($process.Id)"
    return $true
}

function Stop-Bridge($Instance) {
    $listener = @(Get-Listener $Instance.port)
    $managed = @(Get-ManagedBridgeProcesses $Instance)
    $managedPids = @($managed | ForEach-Object { [int]$_.ProcessId })
    if ($listener.Count -gt 0) {
        $foreignListener = @($listener | Where-Object { [int]$_.OwningProcess -notin $managedPids })
        if ($managed.Count -eq 0 -or $foreignListener.Count -gt 0) {
            Write-Log "foreign-owner-refuse-stop name=$($Instance.name) port=$($Instance.port) pid=$($listener[0].OwningProcess)"
            return $false
        }
    }
    if ($managed.Count -gt 0) {
        foreach ($process in @($managed | Sort-Object ProcessId -Descending)) {
            if (-not $DryRun) { Stop-Process -Id ([int]$process.ProcessId) -Force -ErrorAction SilentlyContinue }
            Write-Log "stopped name=$($Instance.name) pid=$($process.ProcessId) dry=$DryRun"
        }
    }

    $terminalExe = Join-Path $Root ("terminals\{0}\terminal64.exe" -f $Instance.name)
    foreach ($process in @(Get-CimInstance Win32_Process -Filter "Name='terminal64.exe'" -ErrorAction SilentlyContinue |
        Where-Object { [string]$_.ExecutablePath -eq $terminalExe })) {
        if (-not $DryRun) { Stop-Process -Id ([int]$process.ProcessId) -Force -ErrorAction Stop }
        Write-Log "stopped-terminal name=$($Instance.name) pid=$($process.ProcessId) dry=$DryRun"
    }
    if (-not $DryRun) { Remove-Item -LiteralPath (Get-PidPath $Instance) -Force -ErrorAction SilentlyContinue }
    return $true
}

if (-not (Test-Path -LiteralPath $ControlPath -PathType Leaf)) {
    throw "Control manifest missing: $ControlPath"
}
$releaseManifest = Get-Content -LiteralPath $ControlPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ([int]$releaseManifest.schema_version -ne 1 -or @($releaseManifest.instances).Count -ne 11) {
    throw 'Control manifest schema/count mismatch'
}
foreach ($instance in $instances) { Assert-InstanceIdentity $instance }

if (-not $DryRun) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogPath), $HoldDir | Out-Null
}
$mutex = New-Object System.Threading.Mutex($false, 'Global\TestgoUnifiedBridgeSupervisor')
try {
    if (-not $mutex.WaitOne(0)) { exit 0 }
} catch { exit 2 }

try {
    if ($Once) {
        $rows = foreach ($instance in $instances) {
            $listener = @(Get-Listener $instance.port)
            $managed = @(Get-ManagedBridgeProcesses $instance)
            $managedPids = @($managed | ForEach-Object { [int]$_.ProcessId })
            [ordered]@{
                name=$instance.name
                port=$instance.port
                held=(Test-Held $instance)
                auto_restart=$instance.auto_restart
                listener=($listener.Count -gt 0)
                managed=($managed.Count -gt 0 -and $listener.Count -gt 0 -and
                    @($listener | Where-Object { [int]$_.OwningProcess -notin $managedPids }).Count -eq 0)
                healthy=(Test-Healthy $instance)
            }
        }
        $rows | ConvertTo-Json -Depth 5 -Compress
        exit 0
    }

    $failures = @{}
    $lastRestart = @{}
    foreach ($instance in $instances) {
        $failures[$instance.name] = 0
        $lastRestart[$instance.name] = [datetime]::MinValue
        if (Test-Held $instance) {
            [void](Stop-Bridge $instance)
            Write-Log "adopt-hold name=$($instance.name) port=$($instance.port)"
        } elseif (-not $instance.auto_restart) {
            Write-Log "policy-hold-missing name=$($instance.name) port=$($instance.port)"
        } elseif ((Get-Listener $instance.port).Count -eq 0) {
            [void](Start-Bridge $instance)
        } elseif (@(Get-ManagedBridgeProcesses $instance).Count -eq 0) {
            Write-Log "foreign-owner-detected name=$($instance.name) port=$($instance.port)"
        }
    }

    while ($true) {
        foreach ($instance in $instances) {
            if (Test-Held $instance) {
                [void](Stop-Bridge $instance)
                $failures[$instance.name] = 0
                continue
            }
            if (-not $instance.auto_restart) {
                Write-Log "policy-refuse-unheld name=$($instance.name) port=$($instance.port)"
                continue
            }
            if (Test-Healthy $instance) {
                if ($failures[$instance.name] -gt 0) { Write-Log "recovered name=$($instance.name)" }
                $failures[$instance.name] = 0
                continue
            }

            $failures[$instance.name] = [int]$failures[$instance.name] + 1
            Write-Log "unhealthy name=$($instance.name) count=$($failures[$instance.name])"
            if ($failures[$instance.name] -lt 3) { continue }
            if (((Get-Date) - $lastRestart[$instance.name]).TotalSeconds -lt 180) { continue }
            if ((Get-Listener $instance.port).Count -gt 0 -and @(Get-ManagedBridgeProcesses $instance).Count -eq 0) {
                Write-Log "foreign-owner-no-restart name=$($instance.name) port=$($instance.port)"
                continue
            }
            [void](Stop-Bridge $instance)
            Start-Sleep -Seconds 3
            [void](Start-Bridge $instance)
            $lastRestart[$instance.name] = Get-Date
            $failures[$instance.name] = 0
        }
        Start-Sleep -Seconds 15
    }
} finally {
    try { $mutex.ReleaseMutex() | Out-Null } catch {}
    $mutex.Dispose()
}
