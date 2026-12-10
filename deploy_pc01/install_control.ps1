param([Parameter(Mandatory=$true)][string]$Root,
      [Parameter(Mandatory=$true)][Security.Principal.SecurityIdentifier]$OperatorSid,
      [Parameter(Mandatory=$true)][string]$PythonHome)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'lab_network.ps1')
$release=Split-Path -Parent $PSScriptRoot
$private=Join-Path $Root 'control-private'
$data=Join-Path $Root 'control-data'
$oldData=Join-Path $Root 'monitor-data'
$oldTask='Mothership-ReadOnly-Monitor'
$newTask='Mothership-Control-Server'
$oldStopped=$false
$newRegistered=$false
Start-Transcript -Path (Join-Path $Root 'control-install.log') -Force
try {
  $principal=New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
  if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'Windows administrator approval required'}
  $manifest=Get-Content -LiteralPath (Join-Path $release 'deployment-manifest.json') -Raw | ConvertFrom-Json
  foreach($entry in $manifest.PSObject.Properties){
    $file=[IO.Path]::GetFullPath((Join-Path $release $entry.Name))
    if(-not $file.StartsWith($release+[IO.Path]::DirectorySeparatorChar,[StringComparison]::OrdinalIgnoreCase)){throw 'Invalid package path'}
    if((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $entry.Value){throw ('Package changed: '+$entry.Name)}
  }
  if(Get-ScheduledTask -TaskName $newTask -ErrorAction SilentlyContinue){throw 'Control task already exists; review current installation before replacing it'}
  $before=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 5
  if($before.read_only -ne $true -or $before.hardware_enabled -ne $false){throw 'Expected passive monitor for handover'}
  $efento=Invoke-RestMethod 'http://127.0.0.1:5080/api/status' -TimeoutSec 5
  $old=Get-ScheduledTask -TaskName $oldTask -ErrorAction Stop
  Export-ScheduledTask -TaskName $oldTask | Set-Content -LiteralPath (Join-Path $Root 'before-control-task.xml') -Encoding Unicode
  foreach($path in @($Root,$release,$pythonHome)){
    & icacls.exe $path /grant '*S-1-5-19:(OI)(CI)RX' /Q
    if($LASTEXITCODE -ne 0){throw 'Service read access failed'}
  }
  New-Item -ItemType Directory -Path $data -Force | Out-Null
  $deviceLock=Join-Path $Root 'deploy_pc01\devices.lock'
  if(-not (Test-Path -LiteralPath $deviceLock)){New-Item -ItemType File -Path $deviceLock | Out-Null}
  foreach($path in @($data,$deviceLock)){
    $grant=if($path -eq $deviceLock){'*S-1-5-19:M'}else{'*S-1-5-19:(OI)(CI)M'}
    & icacls.exe $path /grant $grant /Q
    if($LASTEXITCODE -ne 0){throw 'Service data/ownership lock access failed'}
  }
  & icacls.exe $private /inheritance:r /grant:r '*S-1-5-19:(OI)(CI)RX' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' ('*'+$OperatorSid.Value+':(OI)(CI)F') /Q
  if($LASTEXITCODE -ne 0){throw 'Private key ACL failed'}
  $action=New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "'+(Join-Path $PSScriptRoot 'start_control.ps1')+'" -Root "'+$Root+'" -Supervise') -WorkingDirectory $release
  $trigger=New-ScheduledTaskTrigger -AtStartup;$trigger.Delay='PT20S'
  $service=New-ScheduledTaskPrincipal -UserId 'S-1-5-19' -LogonType ServiceAccount -RunLevel Limited
  $settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
  Register-ScheduledTask -TaskName $newTask -Action $action -Trigger $trigger -Principal $service -Settings $settings -Description 'EPICS hardware control. Starts disarmed; authenticated operator and explicit arm/start required.' | Out-Null
  $newRegistered=$true
  New-NetFirewallRule -Name 'Mothership-Control-HTTPS-8766-Lab' -DisplayName 'Mothership authenticated HTTPS control (lab only)' -Direction Inbound -Action Allow -Profile Any -Protocol TCP -LocalPort 8766 -LocalAddress $labSubnet -RemoteAddress $labSubnet -Program (Join-Path $pythonHome 'python.exe') -EdgeTraversalPolicy Block | Out-Null
  Disable-ScheduledTask -TaskName $oldTask | Out-Null
  New-Item -ItemType File -Force -Path (Join-Path $oldData 'SHUTDOWN') | Out-Null
  $deadline=(Get-Date).AddSeconds(70)
  do {Start-Sleep -Seconds 1;$listeners=@(Get-NetTCPConnection -State Listen -LocalPort 8765,6064 -ErrorAction SilentlyContinue)} while($listeners.Count -and (Get-Date) -lt $deadline)
  if($listeners.Count){throw 'Old monitor has not released ports; no forced termination'}
  $oldStopped=$true
  Start-ScheduledTask -TaskName $newTask
  $ready=$false;$deadline=(Get-Date).AddSeconds(90)
  do {
    Start-Sleep -Seconds 2
    try {$s=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 3
      if($s.control_capable -eq $true -and $s.gateway_read_only -eq $true -and $s.armed -eq $false -and $s.phase -eq 'OBSERVING'){$ready=$true;break}
    } catch {}
  } while((Get-Date) -lt $deadline)
  if(-not $ready){throw 'New disarmed server did not become ready'}
  $after=Invoke-RestMethod 'http://127.0.0.1:5080/api/status' -TimeoutSec 5
  [pscustomobject]@{ready=$true;armed=$s.armed;release=$release;efento_same_run=($after.health.run_id -eq $efento.health.run_id);efento_samples_before=$efento.counts.samples;efento_samples_after=$after.counts.samples} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $data 'installation.json') -Encoding UTF8
  Write-Output 'CONTROL_READY_DISARMED_NO_OUTPUT_COMMANDS_SENT'
} catch {
  Write-Output ('INSTALL_ERROR: '+$_)
  if($newRegistered){Disable-ScheduledTask -TaskName $newTask -ErrorAction Continue | Out-Null;New-Item -ItemType File -Force -Path (Join-Path $data 'SHUTDOWN') | Out-Null}
  if($oldStopped){
    $deadline=(Get-Date).AddSeconds(90)
    do {Start-Sleep -Seconds 1;$listeners=@(Get-NetTCPConnection -State Listen -LocalPort 8765,8766,6064 -ErrorAction SilentlyContinue)} while($listeners.Count -and (Get-Date) -lt $deadline)
    if(-not $listeners.Count){Enable-ScheduledTask -TaskName $oldTask | Out-Null;Start-ScheduledTask -TaskName $oldTask;Write-Output 'RESTORED_READONLY_MONITOR'}
  } else {Enable-ScheduledTask -TaskName $oldTask -ErrorAction Continue | Out-Null}
  throw
} finally {Stop-Transcript}
