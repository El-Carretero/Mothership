param([Parameter(Mandatory=$true)][string]$ManifestHash)
$ErrorActionPreference='Stop'
$root='C:\Users\oh_intern\Documents\Mothership_EPICS'
$stage=Join-Path $root 'validation\pc01_control'
$taskName='Mothership-ReadOnly-Monitor'
$data=Join-Path $root 'monitor-data'
$run=Join-Path $root ('full-tests\trial-'+(Get-Date -Format 'yyyyMMdd-HHmmss'))
$log=Join-Path $data 'full_system_trial_launcher.log'
$process=$null
$disabled=$false
Start-Transcript -Path $log -Force
try {
  $principal=New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
  if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'Administrator access required for the monitor handoff'}
  $manifestPath=Join-Path $stage 'full-manifest.json'
  if((Get-FileHash -LiteralPath $manifestPath).Hash -ne $ManifestHash){throw 'Manifest mismatch'}
  $manifest=Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
  foreach($entry in $manifest.files){
    $target=Join-Path $root $entry.path
    if((Get-FileHash -LiteralPath $target).Hash -ne $entry.sha256){throw ('Source mismatch: '+$entry.path)}
  }

  $installer=Join-Path $root 'installers\VimbaX_Setup-2026-3-Win64.exe'
  if((Get-FileHash -LiteralPath $installer).Hash -ne '5801113008D042AF8167D9C22A42B580014D2B050B27569A99A4BD16FADC01C8'){throw 'SDK installer hash mismatch'}
  $signature=Get-AuthenticodeSignature -LiteralPath $installer
  if($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Allied Vision'){throw 'SDK publisher signature not verified'}
  $sdkRoots=@(Get-ChildItem -LiteralPath 'C:\Program Files' -Directory | Where-Object Name -Match 'Allied.?Vision|Vimba')
  $ctis=@($sdkRoots | ForEach-Object {Get-ChildItem -LiteralPath $_.FullName -Filter VimbaGigETL.cti -Recurse -File})
  if($ctis.Count -eq 0){
    Write-Output 'INSTALLING_SIGNED_VIMBA_SDK'
    $setup=Start-Process -FilePath $installer -ArgumentList '/S' -WindowStyle Hidden -PassThru
    $null=$setup.Handle
    $setup.WaitForExit();$setup.Refresh()
    if($setup.ExitCode -ne 0){throw ('SDK installer exit='+$setup.ExitCode+'; trial not started')}
    $sdkRoots=@(Get-ChildItem -LiteralPath 'C:\Program Files' -Directory | Where-Object Name -Match 'Allied.?Vision|Vimba')
    $ctis=@($sdkRoots | ForEach-Object {Get-ChildItem -LiteralPath $_.FullName -Filter VimbaGigETL.cti -Recurse -File})
  }
  if($ctis.Count -ne 1){throw ('Expected exactly one installed Allied Vision GigE transport layer; found '+$ctis.Count)}
  $env:GENICAM_GENTL64_PATH=$ctis[0].Directory.FullName
  $env:PYTHONUTF8='1'
  [pscustomobject]@{cti=$ctis[0].FullName;sha256=(Get-FileHash -LiteralPath $ctis[0].FullName).Hash} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $data 'full_system_sdk.json') -Encoding UTF8
  Write-Output ('GIGE_TRANSPORT_READY '+$ctis[0].FullName)

  $before=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 5
  if($before.read_only -ne $true -or $before.hardware_enabled -ne $false){throw 'Expected read-only monitor'}
  foreach($i in 1,2){
    $channel=$before.channels.$i
    if($channel.pressure_age -gt 1 -or $null -eq $channel.pressure -or -not $channel.flow_valid){throw ('Fresh feedback required on CH'+$i)}
  }
  $before | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $data 'before_full_system_trial.json') -Encoding UTF8
  $run | Set-Content -LiteralPath (Join-Path $data 'active_full_system_trial.txt') -Encoding ASCII
  Disable-ScheduledTask -TaskName $taskName | Out-Null
  $disabled=$true
  New-Item -ItemType File -Path (Join-Path $data 'SHUTDOWN') -Force | Out-Null
  $deadline=(Get-Date).AddSeconds(55)
  do {
    Start-Sleep -Seconds 1
    $listeners=@(Get-NetTCPConnection -State Listen -LocalPort 8765,6064 -ErrorAction SilentlyContinue)
    $running=(Get-ScheduledTask -TaskName $taskName).State -eq 'Running'
  } while(($listeners.Count -gt 0 -or $running) -and (Get-Date) -lt $deadline)
  if($listeners.Count -gt 0 -or $running){throw 'Monitor did not stop gracefully; trial not started'}
  $arguments=@('-u',('"'+(Join-Path $stage 'full_system_trial.py')+'"'),'--config',('"'+(Join-Path $stage 'original_settings.json')+'"'),'--output',('"'+$run+'"'),'--execute-hardware')
  $process=Start-Process -FilePath (Join-Path $root '.venv\Scripts\python.exe') -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $data 'full_system_trial.stdout.log') -RedirectStandardError (Join-Path $data 'full_system_trial.stderr.log')
  $null=$process.Handle
  Write-Output ('FULL_SYSTEM_TRIAL_STARTED PID='+$process.Id+' OUTPUT='+$run)
  $deadline=(Get-Date).AddSeconds(1260)
  while(-not $process.HasExited -and (Get-Date) -lt $deadline){Start-Sleep -Seconds 2; $process.Refresh()}
  if(-not $process.HasExited){
    if(Test-Path -LiteralPath $run){New-Item -ItemType File -Path (Join-Path $run 'STOP') -Force | Out-Null}
    Write-Output 'DEADLINE_STOP_REQUESTED'
    $null=$process.WaitForExit(60000)
    $process.Refresh()
    if(-not $process.HasExited){throw 'Trial has not exited after STOP; manual intervention required. Process was not force-terminated.'}
  }
  $process.WaitForExit()
  $process.Refresh()
  Write-Output ('FULL_SYSTEM_TRIAL_EXIT='+$process.ExitCode)
  if(Test-Path -LiteralPath (Join-Path $run 'result.json')){Get-Content -LiteralPath (Join-Path $run 'result.json') -Raw}
} catch {
  Write-Output ('FULL_SYSTEM_TRIAL_ERROR: '+$_)
  throw
} finally {
  if($null -ne $process){$process.Refresh()}
  if($disabled -and ($null -eq $process -or $process.HasExited)){
    Enable-ScheduledTask -TaskName $taskName | Out-Null
    Start-ScheduledTask -TaskName $taskName
    Write-Output 'READ_ONLY_MONITOR_RESTART_REQUESTED'
  }
  Stop-Transcript
}
