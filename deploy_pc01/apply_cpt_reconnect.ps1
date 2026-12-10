param([Parameter(Mandatory=$true)][string]$SourceHash)
$ErrorActionPreference='Stop'
$root='C:\Users\oh_intern\Documents\Mothership_EPICS'
$data=Join-Path $root 'monitor-data'
$stage=Join-Path $root 'updates\cpt-reconnect-20261207'
$source=Join-Path $stage 'monitor.py'
$target=Join-Path $root 'epics_server\monitor.py'
$taskName='Mothership-ReadOnly-Monitor'
$usbGroup='2a737441-1930-4402-8d77-b2bebba308a3'
$usbSetting='48e6b7a6-50f5-4782-a5d4-53bb8f07e226'
function Read-UsbPowerSetting([string]$Scheme) {
  $query=& powercfg /query $Scheme $usbGroup
  if($LASTEXITCODE -ne 0){throw 'Unable to read USB power settings'}
  $indices=[regex]::Matches(($query -join [Environment]::NewLine),'(?im)0x([0-9a-f]{8})\s*$')
  if($indices.Count -ne 2){throw 'Unexpected USB power query format'}
  return [pscustomobject]@{ACSettingIndex=[Convert]::ToInt32($indices[0].Groups[1].Value,16);DCSettingIndex=[Convert]::ToInt32($indices[1].Groups[1].Value,16)}
}
$copied=$false
$stopped=$false
$backup=Join-Path $data ('before-cpt-reconnect-'+(Get-Date -Format 'yyyyMMdd-HHmmss')+'.py')
Start-Transcript -Path (Join-Path $data 'cpt_reconnect_update.log') -Force
try {
  $principal=New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
  if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'Administrator access is required'}
  $task=Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
  if((Get-FileHash $source -Algorithm SHA256).Hash -ne $SourceHash){throw 'Staged source hash mismatch'}
  if((Get-FileHash $target -Algorithm SHA256).Hash -ne 'FDF00718634B7851537DC2ED079A2C3EDE813270C8792A6D9E734EA23FC8736C'){throw 'Deployed source changed; review before applying'}
  $before=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 5
  if($before.read_only -ne $true -or $before.hardware_enabled -ne $false){throw 'Expected read-only monitor'}
  $efento=Invoke-RestMethod 'http://127.0.0.1:5080/api/status' -TimeoutSec 5
  $schemeText=& powercfg /getactivescheme
  $scheme=[regex]::Match(($schemeText -join ' '),'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}').Value
  if(-not $scheme){throw 'Unable to identify active power scheme'}
  $oldPower=Read-UsbPowerSetting $scheme
  [pscustomobject]@{time=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds();scheme=$scheme;ACSettingIndex=$oldPower.ACSettingIndex;DCSettingIndex=$oldPower.DCSettingIndex;efento_run_id=$efento.health.run_id;efento_samples=$efento.counts.samples;before=$before} | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $data 'before_cpt_reconnect.json') -Encoding UTF8
  & powercfg /setacvalueindex $scheme $usbGroup $usbSetting 0
  if($LASTEXITCODE -ne 0){throw 'AC USB selective suspend change failed'}
  & powercfg /setdcvalueindex $scheme $usbGroup $usbSetting 0
  if($LASTEXITCODE -ne 0){throw 'DC USB selective suspend change failed'}
  & powercfg /setactive $scheme
  if($LASTEXITCODE -ne 0){throw 'Power scheme activation failed'}
  $power=Read-UsbPowerSetting $scheme
  if($power.ACSettingIndex -ne 0 -or $power.DCSettingIndex -ne 0){throw 'USB suspend readback failed'}
  Write-Output 'USB_SELECTIVE_SUSPEND_AC_DC_DISABLED'
  Copy-Item -LiteralPath $target -Destination $backup
  New-Item -ItemType File -Force -Path (Join-Path $data 'SHUTDOWN') | Out-Null
  $deadline=(Get-Date).AddSeconds(55)
  do {
    Start-Sleep -Seconds 1
    $listeners=@(Get-NetTCPConnection -State Listen -LocalPort 8765,6064 -ErrorAction SilentlyContinue)
    $running=(Get-ScheduledTask -TaskName $taskName).State -eq 'Running'
  } while(($listeners.Count -gt 0 -or $running) -and (Get-Date) -lt $deadline)
  if($listeners.Count -gt 0 -or $running){throw 'Monitor did not stop gracefully; nothing was force-terminated'}
  $stopped=$true
  Copy-Item -LiteralPath $source -Destination $target -Force
  $copied=$true
  if((Get-FileHash $target).Hash -ne $SourceHash){throw 'Installed source hash mismatch'}
  Start-ScheduledTask -TaskName $taskName
  $ready=$false
  $deadline=(Get-Date).AddSeconds(90)
  do {
    Start-Sleep -Seconds 2
    try {
      $state=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 4
      if($state.read_only -eq $true -and $state.hardware_enabled -eq $false){$ready=$true;break}
    } catch {}
  } while((Get-Date) -lt $deadline)
  if(-not $ready){throw 'Updated monitor not ready'}
  $after=Invoke-RestMethod 'http://127.0.0.1:5080/api/status' -TimeoutSec 5
  [pscustomobject]@{time=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds();source_hash=$SourceHash;backup=$backup;scheme=$scheme;ACSettingIndex=$power.ACSettingIndex;DCSettingIndex=$power.DCSettingIndex;efento_same_run=($after.health.run_id -eq $efento.health.run_id);efento_samples_before=$efento.counts.samples;efento_samples_after=$after.counts.samples;state=$state} | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $data 'after_cpt_reconnect.json') -Encoding UTF8
  Write-Output 'CPT_RECONNECT_UPDATE_READY_READ_ONLY'
} catch {
  Write-Output ('UPDATE_ERROR: '+$_)
  if($stopped -and -not (Get-NetTCPConnection -State Listen -LocalPort 8765 -ErrorAction SilentlyContinue)){
    if($copied){Copy-Item -LiteralPath $backup -Destination $target -Force}
    Start-ScheduledTask -TaskName $taskName -ErrorAction Continue
    Write-Output 'RECOVERY_START_REQUESTED'
  }
  throw
} finally {Stop-Transcript}
