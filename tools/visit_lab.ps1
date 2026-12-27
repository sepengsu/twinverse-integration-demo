# Usage from a PowerShell window in the project directory:
# .\tools\visit_lab.ps1 -Capture
# .\tools\visit_lab.ps1 -Full
[CmdletBinding(DefaultParameterSetName='Record')]
param(
    [Parameter(ParameterSetName='Record')][switch]$Capture,
    [Parameter(ParameterSetName='Test',Mandatory=$true)][switch]$Full,
    [ValidateSet('chrome','msedge')][string]$Browser='chrome',
    [string]$Output = ''
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (!$Output) { $Output = Join-Path $root ("recordings\visit-" + (Get-Date -Format 'yyyyMMdd-HHmmss')) }
$Output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Output)
if (Test-Path -LiteralPath $Output) { throw 'Choose a new output directory.' }
foreach ($tool in 'docker','uv') { Get-Command $tool -ErrorAction Stop | Out-Null }
if (!$Full) { Get-Command ffmpeg -ErrorAction Stop | Out-Null }
$listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback,0)
try { $listener.Start(); $port = $listener.LocalEndpoint.Port } finally { $listener.Stop() }
$containerId = $null
Push-Location -LiteralPath $root
try {
    $id = docker run --rm --detach --publish "127.0.0.1:${port}:9092" `
        --env KAFKA_NODE_ID=1 --env KAFKA_PROCESS_ROLES=broker,controller `
        --env KAFKA_LISTENERS=PLAINTEXT://:9092,CONTROLLER://127.0.0.1:9093 `
        --env "KAFKA_ADVERTISED_LISTENERS=PLAINTEXT://127.0.0.1:$port" `
        --env KAFKA_CONTROLLER_LISTENER_NAMES=CONTROLLER --env KAFKA_CONTROLLER_QUORUM_VOTERS=1@127.0.0.1:9093 `
        --env KAFKA_LISTENER_SECURITY_PROTOCOL_MAP=CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT `
        --env KAFKA_INTER_BROKER_LISTENER_NAME=PLAINTEXT --env KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR=1 `
        --env KAFKA_AUTO_CREATE_TOPICS_ENABLE=false --env "KAFKA_HEAP_OPTS=-Xms256m -Xmx512m" apache/kafka:4.1.1
    if ($LASTEXITCODE -ne 0 -or $id -notmatch '^[a-f0-9]{64}$') { throw 'Start Docker Desktop in Linux container mode.' }
    $containerId = $id
    $deadline = (Get-Date).AddSeconds(90)
    do {
        Start-Sleep -Seconds 1
        $up = docker logs $containerId 2>&1 | Select-String -SimpleMatch 'Kafka Server started'
        if ((Get-Date) -gt $deadline) { throw 'Local Kafka startup timeout.' }
    } until ($up)
    $mode = if ($Full) { '--full' } else { '--capture' }
    uv run --frozen --with playwright python -u tools/rehearse_visit.py --output "$Output" --port $port --browser $Browser $mode
    if ($LASTEXITCODE -ne 0) { throw 'Rehearsal did not pass. Review the task record.' }
    if (!$Full) {
        uv run --frozen --with playwright python tools/finish_visit.py "$Output" --browser $Browser
        if ($LASTEXITCODE -ne 0) { throw 'Video edit failed. The two recordings remain available.' }
    }
    Write-Output "Saved to $Output"
} finally {
    if ($containerId) { docker stop --time 10 $containerId | Out-Null }
    Pop-Location
}
