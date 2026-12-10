param([Parameter(Mandatory=$true)][string]$PackageHash)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$data=Join-Path $root 'monitor-data'
$zip=Join-Path $root 'efento-update.zip'
$taskName='Mothership-ReadOnly-Monitor'
Start-Transcript -Path (Join-Path $data 'efento_update.log') -Force
try {
  if((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $PackageHash){throw 'Package hash mismatch'}
  $stamp=Get-Date -Format 'yyyyMMdd-HHmmss'
  $stage=Join-Path $root ('updates\efento-'+$stamp)
  $backup=Join-Path $root ('updates\before-efento-'+$stamp)
  Expand-Archive -LiteralPath $zip -DestinationPath $stage
  $manifest=Get-Content -Raw -LiteralPath (Join-Path $stage 'manifest.json') | ConvertFrom-Json
  foreach($file in $manifest.files){
    $source=[IO.Path]::GetFullPath((Join-Path $stage $file.path))
    $target=[IO.Path]::GetFullPath((Join-Path $root $file.path))
    if(-not $source.StartsWith($stage+'\') -or -not $target.StartsWith($root+'\')){throw 'Invalid package path'}
    if((Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -ne $file.sha256){throw ('File hash mismatch: '+$file.path)}
  }
  $before=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 5
  if($before.read_only -ne $true -or $before.hardware_enabled -ne $false){throw 'Unexpected active server'}
  $efento=Invoke-RestMethod 'http://127.0.0.1:5080/api/status' -TimeoutSec 5
  $collectorId=$efento.health.run_id
  $baseline=[pscustomobject]@{time=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds();version=$efento.version;collector_run_id=$collectorId;samples=$efento.counts.samples;autostart=$efento.settings.autostart}
  $baseline | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $data 'efento_before_update.json') -Encoding UTF8
  New-Item -ItemType File -Force -Path (Join-Path $data 'SHUTDOWN') | Out-Null
  $deadline=(Get-Date).AddSeconds(55)
  do {
    Start-Sleep -Seconds 1
    $listeners=@(Get-NetTCPConnection -State Listen -LocalPort 8765,6064 -ErrorAction SilentlyContinue)
    $running=(Get-ScheduledTask -TaskName $taskName).State -eq 'Running'
  } while(($listeners.Count -gt 0 -or $running) -and (Get-Date) -lt $deadline)
  if($listeners.Count -gt 0 -or $running){throw 'Monitor did not stop gracefully; no process was forcibly terminated'}
  foreach($file in $manifest.files){
    $target=Join-Path $root $file.path
    if(Test-Path -LiteralPath $target){
      $saved=Join-Path $backup $file.path
      New-Item -ItemType Directory -Force -Path (Split-Path -Parent $saved) | Out-Null
      Copy-Item -LiteralPath $target -Destination $saved
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
    Copy-Item -LiteralPath (Join-Path $stage $file.path) -Destination $target -Force
  }
  Start-ScheduledTask -TaskName $taskName
  $ready=$false
  $deadline=(Get-Date).AddSeconds(120)
  do {
    Start-Sleep -Seconds 2
    try {
      $state=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 4
      if($state.read_only -eq $true -and $state.hardware_enabled -eq $false -and $state.environment.connected -eq $true -and $state.environment.sensors.Count -eq 4){$ready=$true;break}
    } catch {}
  } while((Get-Date) -lt $deadline)
  if(-not $ready){throw 'Updated monitor did not become ready; backup is retained for recovery'}
  $after=Invoke-RestMethod 'http://127.0.0.1:5080/api/status' -TimeoutSec 5
  if($after.health.run_id -ne $collectorId -or $after.counts.samples -lt $efento.counts.samples){throw 'Efento collector continuity check failed'}
  $state | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $data 'efento_after_update.json') -Encoding UTF8
  Write-Output 'EFENTO_EPICS_READY_READ_ONLY'
  Write-Output ('Efento collector unchanged: '+$collectorId)
  Write-Output ('Original samples: '+$efento.counts.samples+'; current: '+$after.counts.samples)
} finally {Stop-Transcript}
