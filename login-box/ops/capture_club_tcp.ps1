param([int]$Seconds = 600, [string]$RunName = "live_tcp", [switch]$RestartClient, [ValidateRange(1,65535)][int]$CapturePort = 7010, [switch]$FollowClubGG = $true, [string]$SessionContext = "", [string]$EventsPath = "", [string]$ClubCode = "", [ValidateSet('nics','all')][string]$Components = 'nics', [ValidateSet('port','endpoint')][string]$FilterMode = 'port', [switch]$ProbeReceive)
$ErrorActionPreference = 'Stop'
if ($ProbeReceive -and $FilterMode -ne 'endpoint') { throw 'ProbeReceive requires endpoint filtering to include the separate probe connection' }
if ($RunName -notmatch '^[A-Za-z0-9_-]+$') { throw 'Invalid capture directory name' }
$runDir = Join-Path $PSScriptRoot $RunName
if (Test-Path (Join-Path $runDir 'clubgg.pcapng')) { throw 'Capture already exists; choose a new RunName to preserve it.' }
New-Item -ItemType Directory -Path $runDir -Force | Out-Null
$statePath = Join-Path $runDir 'state.json'
$stopPath = Join-Path $runDir 'STOP'
Remove-Item -LiteralPath $stopPath -ErrorAction SilentlyContinue
$started = $false
$filterOwned = $false
$captureError = $null
$knownPorts = @{}
$knownPorts[$CapturePort] = $true
$knownEndpoints = @{}
function Save-State($status, $detail) {
    @{status=$status; detail=$detail; updated_at=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json | Set-Content -LiteralPath $statePath
}
function Add-CurrentClubFilters {
    if ($FollowClubGG) {
            foreach ($client in Get-Process ClubGG -ErrorAction SilentlyContinue) {
                foreach ($connection in Get-NetTCPConnection -OwningProcess $client.Id -ErrorAction SilentlyContinue | Where-Object { $_.RemotePort -eq 7010 }) {
                    if ($FilterMode -eq 'endpoint') {
                        $endpoint = $connection.RemoteAddress
                        if (-not $knownEndpoints.ContainsKey($endpoint)) {
                            $filterName = 'ClubGGEndpoint' + $knownEndpoints.Count
                            & pktmon filter add $filterName -i $endpoint 2>&1 | Out-File (Join-Path $runDir 'capture.log') -Append
                            if ($LASTEXITCODE -ne 0) { throw "Could not add endpoint filter $endpoint" }
                            $knownEndpoints[$endpoint] = $true
                        }
                        continue
                    }
                    $port = [int]$connection.LocalPort
                    if (-not $knownPorts.ContainsKey($port)) {
                        & pktmon filter add "ClubGGLocal$port" -t TCP -p $port 2>&1 | Out-File (Join-Path $runDir 'capture.log') -Append
                        if ($LASTEXITCODE -ne 0) { throw "Could not add local connection filter $port" }
                        $knownPorts[$port] = $true
                    }
                }
            }
        }

}
try {
    $existing = & pktmon filter list 2>&1 | Out-String
    if ($existing -match '(?m)^\s*\d+\s') { throw 'Existing packet filters found; refusing to change another capture.' }
    $status = & pktmon status 2>&1 | Out-String
    $status | Out-File (Join-Path $runDir 'preflight.log')
    if ($status -match '(?i)running|started' -and $status -notmatch '(?i)not running|not started|stopped') { throw 'A packet capture may already be running; refusing to change it.' }
    if ($FilterMode -eq 'port') {
        & pktmon filter add ClubGGConnection -t TCP -p $CapturePort | Out-File (Join-Path $runDir 'capture.log')
        if ($LASTEXITCODE -ne 0) { throw 'Could not add capture filter' }
    }
    $filterOwned = $true
    Add-CurrentClubFilters
    if ($FilterMode -eq 'endpoint' -and $knownEndpoints.Count -eq 0) { throw 'No active ClubGG endpoint found; refusing an unfiltered capture' }
    & pktmon start --capture --comp $Components --pkt-size 0 --file-size 64 --file-name (Join-Path $runDir 'clubgg.etl') 2>&1 | Out-File (Join-Path $runDir 'capture.log') -Append
    if ($LASTEXITCODE -ne 0) { throw 'Could not start packet capture' }
    $started = $true
    Save-State 'capturing' "$FilterMode filter; $Components components; stop with ops/$RunName/STOP"
    if ($ProbeReceive) {
        # TCP handshake only. Do not send an application message or alter membership.
        $probe = New-Object System.Net.Sockets.TcpClient
        try {
            $endpoint = @($knownEndpoints.Keys)[0]
            $pending = $probe.BeginConnect($endpoint, 7010, $null, $null)
            if (-not $pending.AsyncWaitHandle.WaitOne(5000)) { throw 'TCP probe timed out' }
            $probe.EndConnect($pending)
            @{connected=$true; local_port=$probe.Client.LocalEndPoint.Port; remote_ip=$endpoint; remote_port=7010; application_bytes_sent=0; timestamp=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json | Set-Content (Join-Path $runDir 'probe.json')
        } catch {
            @{connected=$false; error=$_.Exception.Message} | ConvertTo-Json | Set-Content (Join-Path $runDir 'probe.json')
        } finally {
            $probe.Close()
        }
    }
    if ($RestartClient) {
        $install = 'C:\Program Files\ClubGG'
        foreach ($process in Get-Process ClubGG,launcher -ErrorAction SilentlyContinue) {
            if ($process.Path -in @((Join-Path $install 'ClubGG.exe'), (Join-Path $install 'launcher.exe'))) {
                Stop-Process -Id $process.Id -ErrorAction Stop
            }
        }
        Start-Sleep -Seconds 2
        Start-Process -FilePath (Join-Path $install 'launcher.exe') -WorkingDirectory $install
    }
    $deadline = [DateTime]::UtcNow.AddSeconds($Seconds)
    while ([DateTime]::UtcNow -lt $deadline -and -not (Test-Path -LiteralPath $stopPath)) {
        Add-CurrentClubFilters
        Start-Sleep -Seconds 1
    }
} catch {
    $captureError = $_.Exception.Message
    Save-State 'error' $captureError
} finally {
    if ($started) {
        & pktmon counters 2>&1 | Out-File (Join-Path $runDir 'counters.log')
        & pktmon stop 2>&1 | Out-File (Join-Path $runDir 'capture.log') -Append
        & pktmon etl2pcap (Join-Path $runDir 'clubgg.etl') --out (Join-Path $runDir 'clubgg.pcapng') 2>&1 | Out-File (Join-Path $runDir 'capture.log') -Append
        if ($captureError) {
            Save-State 'error' $captureError
        } elseif ($LASTEXITCODE -eq 0) {
            if ($SessionContext -and $EventsPath -and $ClubCode) {
                Save-State 'decoding' 'Export complete; decoding checksum-validated club messages'
                $python = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv\Scripts\python.exe'
                & $python (Join-Path $PSScriptRoot 'decode_club_capture.py') (Join-Path $runDir 'clubgg.pcapng') --club $ClubCode --session $SessionContext --events-out $EventsPath 2>&1 | Out-File (Join-Path $runDir 'decoder.log')
                if ($LASTEXITCODE -ne 0) {
                    Save-State 'error' 'Decoder failed; inspect decoder.log'
                } else {
                    Save-State 'stopped' 'Capture decoded; verification verdict is in join_verdict.json'
                }
            } else {
                Save-State 'stopped' 'Capture exported to clubgg.pcapng; analyze direction and gaps before trusting capture'
            }
        } else {
            Save-State 'error' 'Packet capture export failed; inspect capture.log'
        }
    }
    if ($filterOwned) {
        $filters = & pktmon filter list 2>&1 | Out-String
        $foreign = $filters -split "`n" | Where-Object { $_ -match '^\s*\d+\s' -and $_ -notmatch 'ClubGG(Connection|Local\d+|Endpoint\d+)' }
        if (-not $foreign) {
            & pktmon filter remove 2>&1 | Out-File (Join-Path $runDir 'capture.log') -Append
        } else {
            'Another filter appeared; leaving filters intact to avoid removing it.' | Out-File (Join-Path $runDir 'capture.log') -Append
        }
    }
}
