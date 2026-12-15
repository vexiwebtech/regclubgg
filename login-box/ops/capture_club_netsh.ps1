param([ValidateRange(10,600)][int]$Seconds=30, [string]$RunName='netsh_receive', [switch]$ProbeReceive, [switch]$ExportOnly, [string]$SessionContext='', [string]$EventsPath='', [string]$ClubCode='', [switch]$Snapshot)
$ErrorActionPreference='Stop'
if ($Snapshot -and -not $ExportOnly) { throw 'Snapshot requires ExportOnly; it must not start or stop a recorder' }
if ($RunName -notmatch '^[A-Za-z0-9_-]+$') { throw 'Invalid run name' }
$runDir=Join-Path $PSScriptRoot $RunName
# Refuse only if a real trace already sits here (preserve it). The caller
# (native_capture.py) legitimately pre-creates this directory to drop session.json
# in before launching, so the directory merely existing is NOT a conflict — only an
# existing clubgg.etl is. (Throwing on bare existence died before the try/catch, so
# no error state was written and the bot only saw "exited before becoming ready".)
if ((Test-Path (Join-Path $runDir 'clubgg.etl')) -and -not $ExportOnly) { throw 'Run directory already has a trace; preserve the previous trace' }
if ($ExportOnly -and -not (Test-Path (Join-Path $runDir 'clubgg.etl'))) { throw 'No existing trace to export' }
New-Item -ItemType Directory -Path $runDir -Force | Out-Null
$statePath=Join-Path $runDir 'state.json'
$logPath=Join-Path $runDir 'capture.log'
$tracePath=Join-Path $runDir 'clubgg.etl'
$started=$false
$capturePath=Join-Path $runDir $(if ($Snapshot) { 'snapshot.pcapng' } else { 'clubgg.pcapng' })
$healthPath=Join-Path $runDir $(if ($Snapshot) { 'snapshot_receive_health.json' } else { 'receive_health.json' })
function Save-State($status,$detail) {
    if ($Snapshot) { return }
    @{status=$status;detail=$detail;updated_at=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json | Set-Content $statePath
}
if (-not $ExportOnly) {
try {
    # The club protocol socket is the established non-local game port (historically
    # 7010; the 2026-10-31 build uses 7000). Match any low game port, not a fixed one.
    $connections=@(foreach ($client in Get-Process ClubGG -ErrorAction SilentlyContinue) {
        Get-NetTCPConnection -OwningProcess $client.Id -ErrorAction SilentlyContinue | Where-Object { $_.State -eq 'Established' -and $_.RemoteAddress -match '^\d+\.\d+\.\d+\.\d+$' -and $_.RemoteAddress -notmatch '^127\.' -and $_.RemotePort -lt 8000 -and $_.RemotePort -ne 443 }
    })
    $endpoints=@($connections | Select-Object -ExpandProperty RemoteAddress -Unique)
    if ($endpoints.Count -ne 1) { throw 'Expected one active IPv4 ClubGG game server; refusing unfiltered capture' }
    $endpoint=$endpoints[0]
    $gamePort=@($connections | Select-Object -ExpandProperty RemotePort -Unique)[0]
    $connections | Select-Object LocalAddress,LocalPort,RemoteAddress,RemotePort | ConvertTo-Json | Set-Content (Join-Path $runDir 'connections.json')
    # netsh refuses to start if a trace session already exists. Only stop our own session.
    & netsh trace start capture=yes capturetype=physical report=disabled persistent=no correlation=disabled maxsize=64 filemode=single overwrite=no "tracefile=$tracePath" "IPv4.Address=$endpoint" Ethernet.Type=IPv4 PacketTruncateBytes=65535 2>&1 | Out-File $logPath
    if ($LASTEXITCODE -ne 0) { throw 'netsh capture did not start; inspect capture.log' }
    $started=$true
    Save-State 'capturing' 'Windows NDIS capture active; membership unchanged'
    Start-Sleep -Seconds 5
    if ($ProbeReceive) {
        $probe=New-Object System.Net.Sockets.TcpClient
        try {
            $pending=$probe.BeginConnect($endpoint,$gamePort,$null,$null)
            if (-not $pending.AsyncWaitHandle.WaitOne(5000)) { throw 'TCP probe timed out' }
            $probe.EndConnect($pending)
            @{connected=$true;local_port=$probe.Client.LocalEndPoint.Port;remote_ip=$endpoint;remote_port=$gamePort;application_bytes_sent=0} | ConvertTo-Json | Set-Content (Join-Path $runDir 'probe.json')
        } catch {
            @{connected=$false;error=$_.Exception.Message} | ConvertTo-Json | Set-Content (Join-Path $runDir 'probe.json')
        } finally { $probe.Close() }
    }
    $deadline=[DateTime]::UtcNow.AddSeconds($Seconds-5)
    while ([DateTime]::UtcNow -lt $deadline -and -not (Test-Path (Join-Path $runDir 'STOP'))) { Start-Sleep -Seconds 1 }
} catch {
    Save-State 'error' $_.Exception.Message
    throw
} finally {
    if ($started) {
        & netsh trace stop 2>&1 | Out-File $logPath -Append
        if ($LASTEXITCODE -ne 0) { Save-State 'error' 'netsh trace stop failed'; throw 'Could not stop our trace' }
    }
}
}
Save-State 'exporting' 'Reading complete Ethernet packets from the Windows NDIS event provider'
$output=$null
try {
    $output=New-Object System.IO.BinaryWriter([System.IO.File]::Create($capturePath))
    function Write-Block([uint32]$kind,[byte[]]$body) {
        $padding=(4-($body.Length % 4)) % 4
        [uint32]$size=$body.Length+$padding+12
        $output.Write($kind);$output.Write($size);$output.Write($body)
        if ($padding) { $output.Write((New-Object byte[] $padding)) }
        $output.Write($size)
    }
    $memory=New-Object System.IO.MemoryStream
    $writer=New-Object System.IO.BinaryWriter($memory)
    $writer.Write([uint32]0x1a2b3c4d);$writer.Write([uint16]1);$writer.Write([uint16]0);$writer.Write([long]-1)
    Write-Block 0x0a0d0d0a $memory.ToArray()
    $writer.Dispose();$memory.Dispose()
    Write-Block 1 ([byte[]](1,0,0,0,255,255,0,0))
    $accepted=0;$skipped=0
    # Provider filtering in FilterHashtable can return no events for ETL input.
    # Read the trace and filter decoded event records instead; surface read errors.
    Get-WinEvent -Path $tracePath -Oldest -ErrorAction Stop | Where-Object { $_.ProviderName -eq 'Microsoft-Windows-NDIS-PacketCapture' -and $_.Id -eq 1001 } | ForEach-Object {
        $event=$_
        # Installed provider manifest: Ethernet=1, Start=0x40000000, End=0x80000000,
        # Truncated=0x02000000. Never guess or concatenate incomplete fragments.
        if (($event.Keywords -band 1) -eq 0 -or ($event.Keywords -band 3221225472L) -ne 3221225472L -or ($event.Keywords -band 33554432) -ne 0 -or $event.Properties.Count -lt 4) { $skipped++;return }
        [byte[]]$frame=$event.Properties[3].Value
        if ($frame.Length -ne [uint32]$event.Properties[2].Value) { $skipped++;return }
        [long]$stamp=($event.TimeCreated.ToUniversalTime().Ticks-621355968000000000L)/10
        $memory=New-Object System.IO.MemoryStream
        $writer=New-Object System.IO.BinaryWriter($memory)
        $writer.Write([uint32]0);$writer.Write([uint32]($stamp -shr 32));$writer.Write([uint32]($stamp -band 4294967295L))
        $writer.Write([uint32]$frame.Length);$writer.Write([uint32]$frame.Length);$writer.Write($frame)
        Write-Block 6 $memory.ToArray()
        $writer.Dispose();$memory.Dispose();$accepted++
    }
    $output.Dispose();$output=$null
    @{complete_ethernet_packets=$accepted;skipped_incomplete_or_unsupported=$skipped;source='Microsoft-Windows-NDIS-PacketCapture'} | ConvertTo-Json | Set-Content (Join-Path $runDir $(if ($Snapshot) { 'snapshot_export.json' } else { 'export.json' }))
    $python=Join-Path (Split-Path $PSScriptRoot -Parent) '.venv\Scripts\python.exe'
    $arguments=@((Join-Path $PSScriptRoot 'capture_receive_health.py'),$capturePath,'--out',$healthPath)
    if (Test-Path (Join-Path $runDir 'probe.json')) { $arguments+=@('--probe',(Join-Path $runDir 'probe.json')) }
    & $python @arguments 2>&1 | Out-File (Join-Path $runDir $(if ($Snapshot) { 'snapshot_health.log' } else { 'health.log' }))
    if ($LASTEXITCODE -ne 0) { throw 'Receive health analysis failed' }
    if ($SessionContext -and $EventsPath -and $ClubCode) {
        Save-State 'decoding' 'NDIS capture exported; decoding native club messages'
        $decodeArguments=@((Join-Path $PSScriptRoot 'decode_club_capture.py'),$capturePath,'--club',$ClubCode,'--session',$SessionContext,'--events-out',$EventsPath)
        if ($Snapshot) { $decodeArguments+=@('--report',(Join-Path $runDir 'snapshot_join_verdict.json')) }
        & $python @decodeArguments 2>&1 | Out-File (Join-Path $runDir $(if ($Snapshot) { 'snapshot_decoder.log' } else { 'decoder.log' }))
        if ($LASTEXITCODE -ne 0) { throw 'Native decoder failed; inspect decoder.log' }
        Save-State 'stopped' 'NDIS capture decoded; verification verdict is in join_verdict.json'
    } else {
        Save-State 'stopped' 'NDIS capture exported; inspect receive_health.json before trusting receive visibility'
    }
} catch {
    Save-State 'error' $_.Exception.Message
    throw
} finally { if ($output) { $output.Dispose() } }
