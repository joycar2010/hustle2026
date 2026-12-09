[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)]
    [string]$BundleRoot,
    [string]$StageRoot = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$root = 'D:\QHMT5'
$expectedTarget = [ordered]@{
    private_ip='172.31.5.62'
    computer='EC2AMAZ-2SH9D10'
    instance_id='i-042fed5ae49481f3a'
}
$expectedPayloadNames = @('by02','by03','ic02','ic03','ic02-0','ic03-0','bysys','icsysnew')
$expectedNewNames = @('by02','by03','ic02','ic03','ic02-0','ic03-0')
$existingInstances = @(
    [ordered]@{name='by01';     port=8001; login='2163899';  server='Bybit-Live-3'},
    [ordered]@{name='bysys';    port=8886; login='2325036';  server='Bybit-Live-2'},
    [ordered]@{name='ic01';     port=8021; login='15016910'; server='ICMarketsSC-MT5-6'},
    [ordered]@{name='icsysnew'; port=8887; login='15018846'; server='ICMarketsSC-MT5-6'},
    [ordered]@{name='icsys';    port=8888; login='15015331'; server='ICMarketsSC-MT5-6'}
)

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

function Assert-TargetIdentity {
    $ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Select-Object -ExpandProperty IPAddress)
    if ($expectedTarget.private_ip -notin $ips -or $env:COMPUTERNAME -ne $expectedTarget.computer) {
        throw 'Refusing install: target host identity mismatch'
    }
    if ((Get-InstanceId) -ne $expectedTarget.instance_id) { throw 'Refusing install: target EC2 identity mismatch' }
}

function Assert-ExistingInstance($Instance) {
    $dir = Join-Path $root ("instances\{0}" -f $Instance.name)
    $envPath = Join-Path $dir '.env'
    $mainPath = Join-Path $dir 'app\main.py'
    $terminalPath = Join-Path $root ("terminals\{0}\terminal64.exe" -f $Instance.name)
    foreach ($path in @($envPath,$mainPath,$terminalPath)) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Existing target file missing: $path" }
    }
    $values = Read-Env $envPath
    if ([string]$values.MT5_LOGIN -ne $Instance.login -or
        [string]$values.MT5_SERVER -ne $Instance.server -or
        [int]$values.SERVICE_PORT -ne $Instance.port) {
        throw "Existing target identity mismatch: $($Instance.name)"
    }
}

function Invoke-Robocopy([string]$Source, [string]$Destination, [string[]]$Arguments) {
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    & robocopy.exe $Source $Destination /E /COPY:DAT /DCOPY:DAT /R:1 /W:1 /NFL /NDL /NJH /NJS /NP @Arguments | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "Robocopy failed ($LASTEXITCODE): $Source" }
}

Assert-TargetIdentity
$manifestPath = Join-Path $BundleRoot 'manifest.json'
$payloadRoot = Join-Path $BundleRoot 'payload'
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf) -or
    -not (Test-Path -LiteralPath $payloadRoot -PathType Container)) {
    throw 'Bundle manifest/payload missing'
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ([int]$manifest.schema_version -ne 2 -or [string]$manifest.target.instance_id -ne $expectedTarget.instance_id) {
    throw 'Bundle schema/target mismatch'
}
$payloadNames = @($manifest.instances | ForEach-Object { [string]$_.name } | Sort-Object)
if (Compare-Object ($expectedPayloadNames | Sort-Object) $payloadNames) { throw 'Bundle instance set mismatch' }
if (@($manifest.instances | Where-Object { $_.disposition -eq 'new' }).Count -ne 6) { throw 'Bundle new-instance count mismatch' }

foreach ($instance in $existingInstances) { Assert-ExistingInstance $instance }
foreach ($name in $expectedNewNames) {
    if (Test-Path -LiteralPath (Join-Path $root "instances\$name")) { throw "Unexpected live instance directory: $name" }
    if (Test-Path -LiteralPath (Join-Path $root "terminals\$name")) { throw "Unexpected live terminal directory: $name" }
}
foreach ($port in 8002,8003,8022,8023,8024,8025,8886,8887) {
    if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) {
        throw "Target active Test port blocks stage install: $port"
    }
}

$manifestHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $manifestPath).Hash
if (-not $StageRoot) { $StageRoot = Join-Path $root ("deploy\testgo-stage-{0}" -f $manifestHash.Substring(0,12).ToLowerInvariant()) }
if (Test-Path -LiteralPath $StageRoot) { throw "Stage already exists: $StageRoot" }
$preparedInstances = Join-Path $StageRoot 'prepared\instances'
$preparedTerminals = Join-Path $StageRoot 'prepared\terminals'
$controlDir = Join-Path $StageRoot 'control'
New-Item -ItemType Directory -Force -Path $preparedInstances, $preparedTerminals, $controlDir | Out-Null
& icacls.exe $StageRoot /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' | Out-Null
Copy-Item -LiteralPath $manifestPath -Destination (Join-Path $StageRoot 'manifest.json')

foreach ($row in $manifest.instances) {
    $name = [string]$row.name
    $sourceDir = Join-Path $payloadRoot ("instances\{0}" -f $name)
    $targetDir = Join-Path $preparedInstances $name
    if (-not (Test-Path -LiteralPath (Join-Path $sourceDir 'app\main.py') -PathType Leaf)) {
        throw "Payload main.py missing: $name"
    }
    Copy-Item -LiteralPath $sourceDir -Destination $targetDir -Recurse
    $mainPath = Join-Path $targetDir 'app\main.py'
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $mainPath).Hash -ne [string]$row.staged_main_sha256) {
        throw "Payload SHA mismatch: $name"
    }
    $envValues = Read-Env (Join-Path $targetDir '.env')
    if ([string]$envValues.MT5_LOGIN -ne [string]$row.login -or
        [string]$envValues.MT5_SERVER -ne [string]$row.server -or
        [int]$envValues.SERVICE_PORT -ne [int]$row.port) {
        throw "Payload identity mismatch: $name"
    }

    $python = Join-Path $root ("runtime\releases\v1\venv-{0}\Scripts\python.exe" -f $row.family)
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Target runtime missing: $($row.family)" }
    & $python -m py_compile $mainPath
    if ($LASTEXITCODE -ne 0) { throw "Bridge compile failed: $name" }
    & $python -m pip install --disable-pip-version-check --no-input --dry-run --no-index `
        -r (Join-Path $targetDir 'requirements.txt') | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Target runtime dependency mismatch: $name" }
}

foreach ($name in $expectedNewNames) {
    $row = $manifest.instances | Where-Object { $_.name -eq $name }
    $template = Join-Path $root ("terminals\{0}" -f [string]$row.target_terminal_template)
    $target = Join-Path $preparedTerminals $name
    if (-not (Test-Path -LiteralPath (Join-Path $template 'terminal64.exe') -PathType Leaf)) {
        throw "Broker terminal template missing: $($row.target_terminal_template)"
    }
    Invoke-Robocopy $template $target @('/XD','Bases','logs','temp','Tester','/XF','accounts.dat','common.ini','community.ini','terminal.ini','*.hcc','*.tkc')
    $sourceExeHash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $template 'terminal64.exe')).Hash
    $targetExeHash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $target 'terminal64.exe')).Hash
    if ($sourceExeHash -ne $targetExeHash) { throw "Terminal template copy mismatch: $name" }
}

foreach ($scriptRow in $manifest.control_scripts) {
    $source = Join-Path $payloadRoot ([string]$scriptRow.name)
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $source).Hash -ne [string]$scriptRow.sha256) {
        throw "Control script SHA mismatch: $($scriptRow.name)"
    }
    Copy-Item -LiteralPath $source -Destination (Join-Path $controlDir ([string]$scriptRow.name))
}

$preparedRows = @(
    foreach ($row in $manifest.instances) {
        $name = [string]$row.name
        $instanceDir = Join-Path $preparedInstances $name
        $terminalExe = Join-Path $preparedTerminals "$name\terminal64.exe"
        $stateDb = Join-Path $instanceDir 'state\idempotency.db'
        [ordered]@{
            name=$name
            main_sha256=(Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $instanceDir 'app\main.py')).Hash
            env_sha256=(Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $instanceDir '.env')).Hash
            idempotency_sha256=if (Test-Path -LiteralPath $stateDb -PathType Leaf) { (Get-FileHash -Algorithm SHA256 -LiteralPath $stateDb).Hash } else { '' }
            terminal_sha256=if (Test-Path -LiteralPath $terminalExe -PathType Leaf) { (Get-FileHash -Algorithm SHA256 -LiteralPath $terminalExe).Hash } else { '' }
        }
    }
)
$stage = [ordered]@{
    schema_version=1
    installed_utc=(Get-Date).ToUniversalTime().ToString('o')
    stage_root=$StageRoot
    bundle_manifest_sha256=$manifestHash
    target_instance_id=$expectedTarget.instance_id
    active_instances=8
    new_directories=6
    prepared_instances=$preparedRows
    control_scripts=@(foreach ($scriptRow in $manifest.control_scripts) {
        [ordered]@{name=[string]$scriptRow.name;sha256=(Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $controlDir ([string]$scriptRow.name))).Hash}
    })
    status='prepared_not_active'
}
$stage | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $StageRoot 'stage.json') -Encoding UTF8
$stage | ConvertTo-Json -Compress
