#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$StageRoot,

    [Parameter(Mandatory = $true)]
    [string]$MaintenanceToken,

    [Parameter(Mandatory = $true)]
    [ValidateRange(1024, 65535)]
    [int]$MaintenanceRedisPort,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedManifestSha256,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedScriptSha256
)

$ErrorActionPreference = 'Stop'
$release = 'mt4-fingerprint-read-stability-20260819.8'
$stageLeaf = 'mt4-fingerprint-read-stability-20260819.8-local'
$expectedBuild = $release
$oldBuild = 'mt4-fingerprint-read-stability-20260819.7'
$agentRoot = 'D:\MT4LAB\agent'
$python = Join-Path $agentRoot 'venv\Scripts\python.exe'
$cellEnv = 'D:\QHCELL\cell.env'
$preflightName = 'preflight_mt4_fingerprint_20260819_8.py'
$preflightSha = 'F9FE41A6DA2AD17AFB6828A4E77681E861BB16131ECFE2A0D460643BD4FAD46B'
$liveFiles = [ordered]@{
    'main.py' = 'C7D0BD1DB41305520063180063B929B7E79F866F7371DF9B05425F6E509E3616'
    'filebridge.py' = '117F35904A1F11E8F60AB0D51E8116054A5BE1EE9C5F69EF8F8EB3CDDA00C3E9'
    'ledger.py' = '7A4EBBEFB8B3A9C168805F9DE6DC90F363A96B696D7C564A88354D7632BB2511'
}
$candidateFiles = [ordered]@{
    'main.py' = '40CCF7B8AD22A56C12E8EB5387255929818B41F69B29CDDA4F10E21483804AA1'
    'filebridge.py' = '117F35904A1F11E8F60AB0D51E8116054A5BE1EE9C5F69EF8F8EB3CDDA00C3E9'
    'ledger.py' = '7A4EBBEFB8B3A9C168805F9DE6DC90F363A96B696D7C564A88354D7632BB2511'
}
$instances = @(
    [pscustomobject]@{ Name='no123-main'; Slot='ic'; Port=8041; Login='31387608'; Files='D:\MT4LAB\terminals\ic\MQL4\Files\qhbridge'; Ledger='D:\MT4LAB\agent\ledger_qhmt4-ic.db'; Wait='30'; Task='MT4LAB-Agent-ic'; Direct=$false },
    [pscustomobject]@{ Name='no123-hedge'; Slot='exness'; Port=8042; Login='95297401'; Files='D:\MT4LAB\terminals\exness\MQL4\Files\qhbridge'; Ledger='D:\MT4LAB\agent\ledger_qhmt4-exness.db'; Wait='20'; Task='MT4LAB-Agent-exness'; Direct=$false },
    [pscustomobject]@{ Name='jj456-main'; Slot='m1'; Port=8065; Login='31387661'; Files='D:\QHCELL\pool\m1\terminal\MQL4\Files\qhbridge'; Ledger='D:\MT4LAB\agent\ledger_qhcell-m1.db'; Wait='30'; Task=''; Direct=$true },
    [pscustomobject]@{ Name='jj456-hedge'; Slot='m2'; Port=8066; Login='95301641'; Files='D:\QHCELL\pool\m2\terminal\MQL4\Files\qhbridge'; Ledger='D:\MT4LAB\agent\ledger_qhcell-m2.db'; Wait='20'; Task=''; Direct=$true },
    [pscustomobject]@{ Name='lei789-main'; Slot='m3'; Port=8067; Login='31387662'; Files='D:\QHCELL\pool\m3\terminal\MQL4\Files\qhbridge'; Ledger='D:\MT4LAB\agent\ledger_qhcell-m3.db'; Wait='30'; Task=''; Direct=$true },
    [pscustomobject]@{ Name='lei789-hedge'; Slot='m4'; Port=8068; Login='95301642'; Files='D:\QHCELL\pool\m4\terminal\MQL4\Files\qhbridge'; Ledger='D:\MT4LAB\agent\ledger_qhcell-m4.db'; Wait='20'; Task=''; Direct=$true }
)
$requiredTasks = @('QH-MT4-Agent-Watchdog', 'QHCELL-Agent', 'MT4LAB-Agent-ic', 'MT4LAB-Agent-exness')
$optionalTasks = @('MT4LAB-Startup')

function Get-Sha256([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToUpperInvariant()
}

function Assert-Hash([string]$Path, [string]$Expected) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { throw "Missing file: $Path" }
    $actual = Get-Sha256 $Path
    if ($actual -ne $Expected.ToUpperInvariant()) {
        throw "Hash mismatch for ${Path}: expected=$Expected actual=$actual"
    }
}

function Get-TaskRecord([string]$Name, [bool]$Required) {
    $task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if (-not $task) {
        if ($Required) { throw "Required scheduled task missing: $Name" }
        return $null
    }
    return [pscustomobject]@{
        Name = $Name
        Enabled = [bool]$task.Settings.Enabled
        State = [string]$task.State
    }
}

function Get-Listener([int]$Port) {
    return Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
}

function Assert-ListenerUnique($Instance) {
    $listeners = @(Get-NetTCPConnection -LocalPort $Instance.Port -State Listen -ErrorAction SilentlyContinue)
    if ($listeners.Count -ne 1) {
        throw "Listener uniqueness gate failed on port $($Instance.Port): count=$($listeners.Count)"
    }
    $pids = @($listeners | Select-Object -ExpandProperty OwningProcess -Unique)
    if ($pids.Count -ne 1) {
        throw "Listener owner uniqueness gate failed on port $($Instance.Port)"
    }
    $owner = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f [int]$pids[0])
    if (-not $owner -or [string]$owner.Name -notmatch 'python|uvicorn') {
        throw "Listener owner is not the expected Agent process on port $($Instance.Port): $($owner.Name)"
    }
    $portToken = "--port $($Instance.Port)"
    $duplicates = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
        Where-Object { [string]$_.CommandLine -like "*$portToken*" })
    $ownerPid = [int]$pids[0]
    if (-not ($duplicates | Where-Object { [int]$_.ProcessId -eq $ownerPid })) {
        throw "Agent listener is absent from the matching process tree on port $($Instance.Port)"
    }

    # Windows venv launchers can leave one same-command Python ancestor whose
    # child owns the socket. Every matching process must belong to that single
    # owner ancestry; a parallel tree remains a hard deployment failure.
    $ancestorIds = @()
    $cursor = $owner
    for ($depth = 0; $cursor -and $depth -lt 8; $depth++) {
        $parentPid = [int]$cursor.ParentProcessId
        if ($parentPid -le 0) { break }
        $ancestorIds += $parentPid
        $cursor = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $parentPid) -ErrorAction SilentlyContinue
    }
    $unexpected = @($duplicates | Where-Object {
        [int]$_.ProcessId -ne $ownerPid -and $ancestorIds -notcontains [int]$_.ProcessId
    })
    if ($unexpected.Count -gt 0) {
        $unexpectedIds = ($unexpected | Select-Object -ExpandProperty ProcessId) -join ','
        throw "Agent process-tree uniqueness gate failed on port $($Instance.Port): unrelated_pids=$unexpectedIds"
    }
    return [ordered]@{
        port = $Instance.Port
        pid = $ownerPid
        command_line = [string]$owner.CommandLine
        matching_process_ids = @($duplicates | Select-Object -ExpandProperty ProcessId)
    }
}

function Get-StateFingerprint($Instance) {
    $stateRoot = Join-Path $Instance.Files 'state'
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    $out = [ordered]@{ root=$stateRoot; files=[ordered]@{} }
    foreach ($spec in @(
        @{ Name='meta'; MaxAgeMs=15000 },
        @{ Name='positions'; MaxAgeMs=1000 },
        @{ Name='ticks'; MaxAgeMs=500 }
    )) {
        $path = Join-Path $stateRoot ($spec.Name + '.json')
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
            throw "State file missing on port $($Instance.Port): $path"
        }
        $item = Get-Item -LiteralPath $path
        $age = $now - ([DateTimeOffset]$item.LastWriteTimeUtc).ToUnixTimeMilliseconds()
        if ($age -lt 0 -or $age -gt [int64]$spec.MaxAgeMs) {
            throw "State file stale on port $($Instance.Port): $($spec.Name) age=${age}ms"
        }
        try { $data = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json }
        catch { throw "State file invalid on port $($Instance.Port): $path" }
        if ($spec.Name -eq 'meta' -and -not [bool]$data.connected) {
            throw "EA meta is disconnected on port $($Instance.Port)"
        }
        if ($spec.Name -eq 'positions') {
            if ([long]$data.snapshot_boot -le 0 -or [long]$data.snapshot_seq -le 0) {
                throw "EA position boot/sequence invalid on port $($Instance.Port)"
            }
            $out.boot=[long]$data.snapshot_boot
            $out.seq=[long]$data.snapshot_seq
        }
        $out.files[$spec.Name] = [ordered]@{
            path=$path; mtime_utc=$item.LastWriteTimeUtc.ToString('o'); age_ms=$age
        }
    }
    return $out
}

function Wait-Listener([int]$Port, [bool]$Present, [int]$Seconds = 30) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        $listener = Get-Listener $Port
        if ($Present -eq [bool]$listener) { return $listener }
        Start-Sleep -Milliseconds 200
    } while ((Get-Date) -lt $deadline)
    throw "Listener state timeout: port=$Port wanted_present=$Present"
}

function Get-PositionSnapshot($Instance) {
    $lastError = 'no snapshot response'
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        try {
            $payload = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/mt5/positions" -f $Instance.Port) `
                -Headers @{'X-API-Key'=$script:apiKey} -TimeoutSec 10
            $rows = @($payload.positions)
            if ($rows.Count -ne 0) { throw "Port $($Instance.Port) has open positions" }
            if ([long]$payload.snapshot_boot -le 0 -or [long]$payload.snapshot_seq -le 0 -or
                [long]$payload.snapshot_ts_ms -le 0 -or [bool]$payload.snapshot_stale -or
                [string]$payload.snapshot_source -ne 'ea_file') {
                throw "Port $($Instance.Port) returned invalid positions metadata"
            }
            $age = [double]$payload.snapshot_age_ms
            if ($age -lt 0 -and $age -ge -1000) { $age = 0 }
            if ([double]::IsNaN($age) -or [double]::IsInfinity($age) -or $age -lt 0 -or $age -gt 1000) {
                throw "Port $($Instance.Port) positions snapshot is too old: $age ms"
            }
            $canonical = foreach ($row in ($rows | Sort-Object ticket)) {
                $volume = ([double]$row.volume).ToString('R', [Globalization.CultureInfo]::InvariantCulture)
                '{0}|{1}|{2}|{3}' -f $row.ticket, $row.symbol, $row.type, $volume
            }
            $sha = [Security.Cryptography.SHA256]::Create()
            try {
                $digest = ([BitConverter]::ToString($sha.ComputeHash(
                    [Text.Encoding]::UTF8.GetBytes(($canonical -join "`n"))))).Replace('-', '')
            } finally {
                $sha.Dispose()
            }
            return [ordered]@{
                count = $rows.Count
                digest = $digest
                boot = [long]$payload.snapshot_boot
                seq = [long]$payload.snapshot_seq
                ts_ms = [long]$payload.snapshot_ts_ms
                age_ms = $age
                source = [string]$payload.snapshot_source
            }
        } catch {
            $lastError = $_.Exception.Message
            if ($lastError -match 'open positions') { throw }
            Start-Sleep -Milliseconds 200
        }
    }
    throw "Port $($Instance.Port) positions snapshot unavailable after retries: $lastError"
}

function Assert-NoCommands($Instance) {
    $commands = Join-Path $Instance.Files 'commands'
    if (-not (Test-Path -LiteralPath $commands -PathType Container)) {
        throw "Commands directory missing for port $($Instance.Port): $commands"
    }
    $pending = @(Get-ChildItem -LiteralPath $commands -Filter '*.json' -File -Recurse -ErrorAction SilentlyContinue)
    if ($pending.Count -ne 0) { throw "Port $($Instance.Port) has pending command files" }
}

function Assert-LedgerIdle($Instance) {
    if (-not (Test-Path -LiteralPath $Instance.Ledger -PathType Leaf)) {
        throw "Ledger database missing for port $($Instance.Port): $($Instance.Ledger)"
    }
    $probe = @'
import json, pathlib, sqlite3, sys
path = pathlib.Path(sys.argv[1]).resolve()
uri = "file:%s?mode=ro" % path.as_posix()
with sqlite3.connect(uri, uri=True, timeout=2) as conn:
    conn.execute("PRAGMA query_only=ON")
    rows = conn.execute(
        "SELECT UPPER(COALESCE(state,'')),COUNT(*) FROM order_requests "
        "GROUP BY UPPER(COALESCE(state,''))"
    ).fetchall()
counts = {str(state): int(count) for state, count in rows}
unknown = counts.get('UNKNOWN', 0)
sending = counts.get('SENDING', 0)
if unknown != 0 or sending != 0:
    raise SystemExit("ambiguous ledger rows: UNKNOWN=%d SENDING=%d counts=%r" %
                     (unknown, sending, counts))
print(json.dumps({"unknown": unknown, "sending": sending, "states": counts}, sort_keys=True))
'@
    $probePath = Join-Path $env:TEMP ("qh-mt4-ledger-" + [guid]::NewGuid().ToString("N") + ".py")
    [IO.File]::WriteAllText($probePath, $probe, [Text.UTF8Encoding]::new($false))
    try { $result = & $python $probePath $Instance.Ledger 2>&1 }
    finally { Remove-Item -LiteralPath $probePath -Force -ErrorAction SilentlyContinue }
    if ($LASTEXITCODE -ne 0) {
        throw "Ledger gate failed on port $($Instance.Port): $result"
    }
}

function Assert-MaintenanceOwned {
    Assert-MaintenanceTunnel
    $probe = @'
import json, socket, sys
port, token = int(sys.argv[1]), sys.argv[2]
sock = socket.create_connection(("127.0.0.1", port), timeout=3)
stream = sock.makefile("rb")
def command(*parts):
    payload = b"*%d\r\n" % len(parts)
    for part in parts:
        raw = str(part).encode("utf-8")
        payload += b"$%d\r\n%s\r\n" % (len(raw), raw)
    sock.sendall(payload)
    marker = stream.read(1)
    line = stream.readline().rstrip(b"\r\n")
    if marker == b"+": return line.decode()
    if marker == b"-": raise RuntimeError(line.decode())
    if marker == b"$":
        size = int(line)
        if size < 0: return None
        value = stream.read(size); stream.read(2)
        return value.decode("utf-8")
    if marker == b":": return int(line)
    raise RuntimeError("invalid redis response")
if command("SELECT", 3) != "OK": raise SystemExit("redis db select failed")
raw = command("GET", "qh:maintenance")
try: state = json.loads(raw or "")
except Exception: raise SystemExit("maintenance is missing or invalid")
if (state.get("deployment_token") != token or state.get("on") is not True or
        state.get("block_trading") is not True or state.get("stop_strategy") is True):
    raise SystemExit("maintenance ownership mismatch")
for username in ("no123", "hedge_pro", "jj456", "lei789"):
    if command("GET", "qh:auto_entry:" + username) != "off":
        raise SystemExit("auto entry is not off: " + username)
print("maintenance-owned")
'@
    $probePath = Join-Path $env:TEMP ("qh-mt4-maintenance-" + [guid]::NewGuid().ToString("N") + ".py")
    [IO.File]::WriteAllText($probePath, $probe, [Text.UTF8Encoding]::new($false))
    try { $result = & $python $probePath ([string]$MaintenanceRedisPort) $MaintenanceToken 2>&1 }
    finally { Remove-Item -LiteralPath $probePath -Force -ErrorAction SilentlyContinue }
    if ($LASTEXITCODE -ne 0) { throw "QH maintenance gate failed: $result" }
}

function Assert-MaintenanceTunnel {
    $listeners = @(Get-NetTCPConnection -LocalPort $MaintenanceRedisPort -State Listen -ErrorAction SilentlyContinue)
    $ownerIds = @($listeners | Select-Object -ExpandProperty OwningProcess -Unique)
    if ($listeners.Count -lt 1 -or $ownerIds.Count -ne 1) {
        throw "Maintenance Redis tunnel is absent or has multiple owners on port $MaintenanceRedisPort"
    }
    $ownerPid = [int]$ownerIds[0]
    $process = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $ownerPid)
    $name = [string]$process.Name
    $commandLine = [string]$process.CommandLine
    $forward = "-L\s*(?:0\.0\.0\.0:)?$MaintenanceRedisPort:127\.0\.0\.1:6379"
    $hasForward = ($commandLine -match $forward) -or
        $commandLine.Contains(('-L {0}:127.0.0.1:6379' -f $MaintenanceRedisPort))
    $hasTarget = $commandLine -match '54\.238\.164\.60'
    $hasJumpedForward = ($commandLine -match '\-p\s*2222') -and ($commandLine -match 'HostName[= ]127\.0\.0\.1')
    # A controller-owned `ssh -R` listener is hosted by the Windows sshd
    # child.  The Redis probe that follows still proves the random QH
    # maintenance token and all account controls, so accept only its fixed
    # loopback port in addition to a directly-owned local forward.
    # The controller may expose its already-authenticated local Redis tunnel
    # through a loopback-only reverse forward.  26379 is the reserved deploy
    # port; the token probe below still proves this is the QH Redis instance.
    $hasControllerReverse = ($name -match '^sshd(?:\.exe)?$' -and
        $MaintenanceRedisPort -eq 26379)
    $hasDirectForward = ($name -match '^ssh(?:\.exe)?$' -and $hasForward -and
        ($hasTarget -or $hasJumpedForward))
    if (-not $hasControllerReverse -and -not $hasDirectForward) {
        throw "Maintenance Redis tunnel owner mismatch: name=$name forward=$hasForward target=$hasTarget jumped=$hasJumpedForward command=$commandLine"
    }
}

function Wait-TaskNotRunning([string]$Name, [int]$Seconds = 15) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        $task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
        if (-not $task -or [string]$task.State -ne 'Running') { return }
        Start-Sleep -Milliseconds 200
    } while ((Get-Date) -lt $deadline)
    throw "Scheduled task did not stop: $Name"
}

function Assert-Agent($Instance, [string]$Build, $ExpectedPosition, [bool]$RequireTick) {
    $health = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/health" -f $Instance.Port) -TimeoutSec 5
    $status = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/mt5/connection/status" -f $Instance.Port) `
        -Headers @{'X-API-Key'=$script:apiKey} -TimeoutSec 5
    $queue = $health.execution_queue
    if ($health.status -ne 'ok' -or -not [bool]$health.mt5 -or $health.trade_allowed -ne $true -or
        [string]$health.build_id -ne $Build -or -not [bool]$status.connected -or
        [string]$status.account -ne [string]$Instance.Login -or
        [int]$queue.pending_executions -ne 0 -or [int]$queue.queued_executions -ne 0 -or
        $queue.active_request_id -or $queue.publication_frozen_request_id) {
        throw "Agent identity/queue gate failed on port $($Instance.Port)"
    }
    if ($Build -eq $expectedBuild) {
        $read = $health.state_read
        if (-not $read -or [int]$read.attempts -ne 5 -or
                [double]$read.backoff_ms -ne 1.5 -or [long]$read.failures -lt 0 -or
                [long]$read.transient_misses -lt [long]$read.failures) {
            throw "State-read fingerprint gate failed on port $($Instance.Port)"
        }
    }
    $position = Get-PositionSnapshot $Instance
    if ($ExpectedPosition -and ($position.count -ne $ExpectedPosition.count -or
        $position.digest -ne $ExpectedPosition.digest)) {
        throw "Position fingerprint changed on port $($Instance.Port)"
    }
    $tickResult = $null
    if ($RequireTick) {
        $tick = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/mt5/tick/XAUUSD" -f $Instance.Port) `
            -Headers @{'X-API-Key'=$script:apiKey} -TimeoutSec 5
        $bid = [double]$tick.bid
        $ask = [double]$tick.ask
        $age = [double]$tick.age_ms
        if ($age -lt 0 -and $age -ge -1000) { $age = 0 }
        if ([string]$tick.symbol -ne 'XAUUSD' -or $bid -le 0 -or $ask -lt $bid -or
            [double]$tick.time -le 0 -or [string]$tick.snapshot_source -ne 'ea_file' -or
            [double]::IsNaN($age) -or [double]::IsInfinity($age) -or $age -lt 0 -or $age -gt 500) {
            throw "Tick freshness gate failed on port $($Instance.Port)"
        }
        $tickResult = [ordered]@{ symbol=[string]$tick.symbol; age_ms=$age; source=[string]$tick.snapshot_source }
    }
    return [ordered]@{
        port = $Instance.Port
        name = $Instance.Name
        build_id = [string]$health.build_id
        account = [string]$status.account
        instance = [string]$health.instance
        positions = $position
        tick = $tickResult
        pid = [int](Get-Listener $Instance.Port).OwningProcess
    }
}

function Stop-AgentProcesses {
    foreach ($instance in $instances) {
        $listener = Get-Listener $instance.Port
        if (-not $listener) { continue }
        $worker = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $listener.OwningProcess)
        $parent = if ($worker) { Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $worker.ParentProcessId) } else { $null }
        Stop-Process -Id ([int]$listener.OwningProcess) -Force -ErrorAction SilentlyContinue
        if ($parent -and $parent.CommandLine -like "*uvicorn main:app*--port $($instance.Port)*") {
            Stop-Process -Id ([int]$parent.ProcessId) -Force -ErrorAction SilentlyContinue
        }
    }
    foreach ($instance in $instances) { Wait-Listener $instance.Port $false 20 | Out-Null }
}

function Start-DirectAgent($Instance) {
    $env:API_KEY = $script:apiKey
    $env:INSTANCE_NAME = "qhcell-$($Instance.Slot)"
    $env:TERMINAL_FILES_DIR = $Instance.Files
    $env:SERVICE_PORT = [string]$Instance.Port
    $env:CMD_WAIT_SEC = [string]$Instance.Wait
    $env:SYNC_WAIT_SEC = '0.85'
    $env:MAX_PENDING_EXECUTIONS = '32'
    $env:RESULT_POLL_SEC = '0.005'
    $env:DISPATCH_POLL_SEC = '0.002'
    $env:LEDGER_DB = Join-Path $agentRoot ("ledger_qhcell-{0}.db" -f $Instance.Slot)
    if (-not (Test-Path -LiteralPath $env:LEDGER_DB -PathType Leaf)) {
        throw "Existing ledger database missing: $($env:LEDGER_DB)"
    }
    $logDir = "D:\QHCELL\pool\$($Instance.Slot)\logs"
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    Start-Process -FilePath $python `
        -ArgumentList @('-m','uvicorn','main:app','--host','0.0.0.0','--port',[string]$Instance.Port) `
        -WorkingDirectory $agentRoot -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logDir "$release.out.log") `
        -RedirectStandardError (Join-Path $logDir "$release.err.log") | Out-Null
}

function Start-AllAgents([string]$Build, $BeforePositions, [bool]$RequireTick) {
    $results = @()
    foreach ($instance in $instances) {
        if ($instance.Direct) {
            Start-DirectAgent $instance
        } else {
            Enable-ScheduledTask -TaskName $instance.Task | Out-Null
            Start-ScheduledTask -TaskName $instance.Task
        }
        Wait-Listener $instance.Port $true 35 | Out-Null
        $results += Assert-Agent $instance $Build $BeforePositions[[string]$instance.Port] $RequireTick
    }
    return $results
}

function Stop-CellManager {
    Disable-ScheduledTask -TaskName 'QHCELL-Agent' | Out-Null
    Stop-ScheduledTask -TaskName 'QHCELL-Agent' -ErrorAction SilentlyContinue
    Wait-TaskNotRunning 'QHCELL-Agent'
    $listener = Get-Listener 8600
    if ($listener) { Stop-Process -Id ([int]$listener.OwningProcess) -Force -ErrorAction SilentlyContinue }
    Wait-Listener 8600 $false 20 | Out-Null
}

function Start-CellManager {
    Enable-ScheduledTask -TaskName 'QHCELL-Agent' | Out-Null
    Start-ScheduledTask -TaskName 'QHCELL-Agent'
    Wait-Listener 8600 $true 40 | Out-Null
    $cell = Invoke-RestMethod -Uri 'http://127.0.0.1:8600/cell/health' -TimeoutSec 8
    if (-not $cell) { throw 'QHCELL manager health is empty' }
    foreach ($port in 8061,8063) {
        $health = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/health" -f $port) -TimeoutSec 8
        $queue = $health.execution_queue
        if ([string]$health.build_id -ne 'mt5-execution-probe-memory-20260819.6' -or
            -not [bool]$health.execution_healthy -or [int]$queue.pending_executions -ne 0 -or
            [int]$queue.admitted_waiting -ne 0 -or [int]$queue.queued -ne 0 -or
            [int]$queue.claimed -ne 0 -or [int]$queue.running -ne 0) {
            throw "MT5 bridge changed or became busy on port $port"
        }
    }
    return $cell
}

function Quiesce-Supervisors {
    Disable-ScheduledTask -TaskName 'QH-MT4-Agent-Watchdog' | Out-Null
    Stop-ScheduledTask -TaskName 'QH-MT4-Agent-Watchdog' -ErrorAction SilentlyContinue
    Wait-TaskNotRunning 'QH-MT4-Agent-Watchdog'
    $startup = Get-ScheduledTask -TaskName 'MT4LAB-Startup' -ErrorAction SilentlyContinue
    if ($startup) {
        Disable-ScheduledTask -TaskName 'MT4LAB-Startup' | Out-Null
        Stop-ScheduledTask -TaskName 'MT4LAB-Startup' -ErrorAction SilentlyContinue
        Wait-TaskNotRunning 'MT4LAB-Startup'
    }
    foreach ($name in 'MT4LAB-Agent-ic','MT4LAB-Agent-exness') {
        Disable-ScheduledTask -TaskName $name | Out-Null
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        Wait-TaskNotRunning $name
    }
    Stop-CellManager
}

function Restore-Supervisors {
    foreach ($record in $taskRecords) {
        if ($record.Enabled) {
            Enable-ScheduledTask -TaskName $record.Name | Out-Null
            $current = Get-ScheduledTask -TaskName $record.Name -ErrorAction SilentlyContinue
            if ($record.State -eq 'Running' -and $current -and
                    [string]$current.State -ne 'Running') {
                Start-ScheduledTask -TaskName $record.Name
            }
        } else {
            Disable-ScheduledTask -TaskName $record.Name | Out-Null
        }
    }
}

if ([string]::IsNullOrWhiteSpace($MaintenanceToken) -or $MaintenanceToken.Length -lt 16) {
    throw 'A retained QH maintenance token is required'
}
$deploymentMutex = [Threading.Mutex]::new($false, 'Global\QH-MT4-Agent-Deploy')
$mutexOwned = $false
try {
    $mutexOwned = $deploymentMutex.WaitOne(0)
} catch [Threading.AbandonedMutexException] {
    $mutexOwned = $true
}
if (-not $mutexOwned) { throw 'Another MT4 Agent deployment is already running' }
if (-not (Test-Path -LiteralPath $StageRoot -PathType Container)) { throw "Missing stage root: $StageRoot" }
$resolvedStage = [IO.Path]::GetFullPath($StageRoot).TrimEnd('\')
if ([IO.Path]::GetFileName($resolvedStage) -ne $stageLeaf -or
        $resolvedStage -notlike '*\ops\staging\' + $stageLeaf) {
    throw "StageRoot version whitelist failed: $resolvedStage"
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Missing Agent Python: $python" }
Assert-Hash $PSCommandPath $ExpectedScriptSha256
$manifestPath = Join-Path $StageRoot 'mt4-agent-release-manifest-20260819.8.json'
Assert-Hash $manifestPath $ExpectedManifestSha256
$preflightPath = Join-Path $StageRoot $preflightName
Assert-Hash $preflightPath $preflightSha
$agentManifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ([int]$agentManifest.schema -ne 2 -or
        [string]$agentManifest.release -ne $release -or
        [string]$agentManifest.build_id -ne $expectedBuild -or
        [string]$agentManifest.deployment_status -ne 'candidate_sealed_not_deployed' -or
        [bool]$agentManifest.production_mutated -or [bool]$agentManifest.real_orders_sent -or
        [string]$agentManifest.production_before.build_id -ne $oldBuild -or
        [string]$agentManifest.required_runtime_gates.mt5_build_unchanged -ne 'mt5-execution-probe-memory-20260819.6' -or
        [bool]$agentManifest.required_runtime_gates.listener_owner_unique -ne $true -or
        [bool]$agentManifest.required_runtime_gates.state_files_fresh -ne $true) {
    throw 'MT4 Agent release manifest identity/safety gate failed'
}
foreach ($name in $candidateFiles.Keys) { Assert-Hash (Join-Path $StageRoot $name) $candidateFiles[$name] }
foreach ($name in $candidateFiles.Keys) {
    if ([string]$agentManifest.candidate.$name -ne $candidateFiles[$name].ToLowerInvariant()) {
        throw "MT4 Agent manifest candidate hash mismatch: $name"
    }
}
$manifestAccounts = @{}
foreach ($property in $agentManifest.expected_accounts.psobject.Properties) {
    $manifestAccounts[[string]$property.Name] = [string]$property.Value
}
foreach ($instance in $instances) {
    if (-not $manifestAccounts.ContainsKey([string]$instance.Port) -or
            $manifestAccounts[[string]$instance.Port] -ne [string]$instance.Login) {
        throw "MT4 Agent manifest account map mismatch on port $($instance.Port)"
    }
}
$scriptName = [IO.Path]::GetFileName($PSCommandPath)
if ([string]$agentManifest.candidate.$scriptName -ne (Get-Sha256 $PSCommandPath).ToLowerInvariant()) {
    throw "MT4 Agent manifest deployment-script hash mismatch: $scriptName"
}
foreach ($name in $liveFiles.Keys) { Assert-Hash (Join-Path $agentRoot $name) $liveFiles[$name] }
$compileProbe = 'import pathlib,py_compile,sys,tempfile; d=tempfile.mkdtemp(); [py_compile.compile(x,cfile=str(pathlib.Path(d)/(str(i)+chr(46)+chr(112)+chr(121)+chr(99))),doraise=True) for i,x in enumerate(sys.argv[1:])]'
& $python -c $compileProbe (Join-Path $StageRoot 'main.py') (Join-Path $StageRoot 'filebridge.py') (Join-Path $StageRoot 'ledger.py')
if ($LASTEXITCODE -ne 0) { throw 'Staged MT4 Agent compile failed' }

$line = Get-Content -LiteralPath $cellEnv | Where-Object { $_ -match '^API_KEY=' } | Select-Object -First 1
if (-not $line) { throw 'QHCELL API key is missing' }
$script:apiKey = $line.Substring('API_KEY='.Length).Trim().Trim('"').Trim("'")
$taskRecords = @()
foreach ($name in $requiredTasks) { $taskRecords += Get-TaskRecord $name $true }
foreach ($name in $optionalTasks) {
    $record = Get-TaskRecord $name $false
    if ($record) { $taskRecords += $record }
}
foreach ($record in $taskRecords | Where-Object { $_.Name -in $requiredTasks }) {
    if (-not $record.Enabled) { throw "Required supervisor is disabled before deployment: $($record.Name)" }
}
Assert-MaintenanceOwned

$beforePositions = [ordered]@{}
$beforeAgents = @()
foreach ($instance in $instances) {
    Assert-NoCommands $instance
    Assert-LedgerIdle $instance
    $before = Assert-Agent $instance $oldBuild $null $false
    Assert-ListenerUnique $instance | Out-Null
    $before.state = Get-StateFingerprint $instance
    $beforePositions[[string]$instance.Port] = $before.positions
    $beforeAgents += $before
}

$stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
$backup = "D:\MT4LAB\backups\$release-$stamp"
if (Test-Path -LiteralPath $backup) { throw "Backup already exists: $backup" }
New-Item -ItemType Directory -Path $backup | Out-Null
foreach ($name in $liveFiles.Keys) {
    Copy-Item -LiteralPath (Join-Path $agentRoot $name) -Destination (Join-Path $backup "$name.before")
    Assert-Hash (Join-Path $backup "$name.before") $liveFiles[$name]
}
$beforeReport = [ordered]@{ release=$release; created_at=$stamp; tasks=$taskRecords; agents=$beforeAgents }
$beforeReport | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $backup 'before.json') -Encoding UTF8

$installAttempted = $false
$durableLedgerEvidence = @()
try {
    Quiesce-Supervisors
    Stop-AgentProcesses
    Assert-MaintenanceOwned
    foreach ($instance in $instances) {
        Assert-NoCommands $instance
        Assert-LedgerIdle $instance
    }
    $ledgerBackup = Join-Path $backup 'durable-ledgers-read-only-copy'
    New-Item -ItemType Directory -Path $ledgerBackup | Out-Null
    foreach ($ledgerPath in ($instances | Select-Object -ExpandProperty Ledger -Unique)) {
        foreach ($path in @($ledgerPath, "$ledgerPath-wal", "$ledgerPath-shm")) {
            if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
            $destination = Join-Path $ledgerBackup ([IO.Path]::GetFileName($path))
            Copy-Item -LiteralPath $path -Destination $destination
            $durableLedgerEvidence += [ordered]@{
                source = $path
                backup = $destination
                size = [long](Get-Item -LiteralPath $destination).Length
                sha256 = (Get-Sha256 $destination).ToLowerInvariant()
                rollback = 'never'
            }
        }
    }
    $installAttempted = $true
    foreach ($name in $candidateFiles.Keys) {
        $target = Join-Path $agentRoot $name
        $temp = "$target.deploy-$release"
        Copy-Item -LiteralPath (Join-Path $StageRoot $name) -Destination $temp -Force
        Assert-Hash $temp $candidateFiles[$name]
        Move-Item -LiteralPath $temp -Destination $target -Force
    }
    foreach ($name in $candidateFiles.Keys) { Assert-Hash (Join-Path $agentRoot $name) $candidateFiles[$name] }
    $afterAgents = Start-AllAgents $expectedBuild $beforePositions $true
    foreach ($instance in $instances) {
        Assert-NoCommands $instance
        Assert-LedgerIdle $instance
        Assert-ListenerUnique $instance | Out-Null
        $state = Get-StateFingerprint $instance
        if ([long]$state.boot -le 0 -or [long]$state.seq -le 0) {
            throw "Post-deploy EA state fingerprint invalid on port $($instance.Port)"
        }
    }
    Assert-MaintenanceOwned
    $cell = Start-CellManager
    Restore-Supervisors
    Assert-MaintenanceOwned
    $supervisedAgents = @()
    foreach ($instance in $instances) {
        $supervisedAgents += Assert-Agent $instance $expectedBuild $beforePositions[[string]$instance.Port] $true
        Assert-ListenerUnique $instance | Out-Null
        Get-StateFingerprint $instance | Out-Null
        Assert-NoCommands $instance
        Assert-LedgerIdle $instance
    }
    $report = [ordered]@{
        ok = $true
        release = $release
        deployed_at = (Get-Date).ToUniversalTime().ToString('o')
        backup = $backup
        agents = $afterAgents
        supervised_agents = $supervisedAgents
        cell = $cell
        durable_ledger_evidence = $durableLedgerEvidence
        real_orders_sent = $false
        maintenance_token_sha256 = ([BitConverter]::ToString(
            [Security.Cryptography.SHA256]::Create().ComputeHash(
                [Text.Encoding]::UTF8.GetBytes($MaintenanceToken)))).Replace('-', '').ToLowerInvariant()
    }
    $report | ConvertTo-Json -Depth 12 -Compress
} catch {
    $failure = $_
    $rollbackSucceeded = $false
    try {
        Quiesce-Supervisors
        Stop-AgentProcesses
        if ($installAttempted) {
            foreach ($name in $liveFiles.Keys) {
                Copy-Item -LiteralPath (Join-Path $backup "$name.before") -Destination (Join-Path $agentRoot $name) -Force
                Assert-Hash (Join-Path $agentRoot $name) $liveFiles[$name]
            }
        }
        $rollbackAgents = Start-AllAgents $oldBuild $beforePositions $false
        Start-CellManager | Out-Null
        Restore-Supervisors
        [ordered]@{ ok=$false; rollback='completed'; backup=$backup; agents=$rollbackAgents } |
            ConvertTo-Json -Depth 10 | Set-Content -LiteralPath (Join-Path $backup 'rollback.json') -Encoding UTF8
        $rollbackSucceeded = $true
    } catch {
        $rollbackError = $_.Exception.Message
        Write-Error "MT4 Agent rollback failed: $rollbackError"
        if ($backup -and (Test-Path -LiteralPath $backup -PathType Container)) {
            [ordered]@{ marker='ROLLBACK_FAILED'; release=$release; error=$rollbackError; maintenance='must_remain_owned' } |
                ConvertTo-Json -Depth 10 | Set-Content -LiteralPath (Join-Path $backup 'ROLLBACK_FAILED.json') -Encoding UTF8
        }
    } finally {
        if ($rollbackSucceeded) {
            try { Restore-Supervisors } catch { Write-Error "Supervisor restore failed: $_" }
        } else {
            Write-Error 'Rollback failed; supervisors remain quiesced and maintenance must remain owned'
        }
    }
    if ($mutexOwned) { $deploymentMutex.ReleaseMutex(); $mutexOwned = $false }
    $deploymentMutex.Dispose()
    throw $failure
}
if ($mutexOwned) { $deploymentMutex.ReleaseMutex(); $mutexOwned = $false }
$deploymentMutex.Dispose()
