# Run once with administrator approval on PC01. Never starts an actuation mode.
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$data=Join-Path $root 'monitor-data'
$taskName='Mothership-ReadOnly-Monitor'
$ruleName='Mothership-ReadOnly-Web-8765-Lab'
$pythonHome='C:\Users\oh_intern\AppData\Local\Programs\Python\Python313'
$basePython=Join-Path $pythonHome 'python.exe'
New-Item -ItemType Directory -Force -Path $data | Out-Null
Start-Transcript -Path (Join-Path $data 'autostart_install.log') -Force
try {
  $identity=[Security.Principal.WindowsIdentity]::GetCurrent()
  $principal=New-Object Security.Principal.WindowsPrincipal($identity)
  if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'Administrator approval is required to register a boot task.'}
  foreach($path in @($basePython,(Join-Path $root '.venv\Scripts\python.exe'),(Join-Path $PSScriptRoot 'start_monitor.ps1'))){
    if(-not (Test-Path -LiteralPath $path)){throw ('Required file missing: '+$path)}
  }
  # LocalService has no administrator rights or stored user password. Give it
  # read/execute only on the application and Python; writes only in monitor-data.
  foreach($path in @($root,$pythonHome)){
    & icacls.exe $path /grant '*S-1-5-19:(OI)(CI)RX' /Q
    if($LASTEXITCODE -ne 0){throw ('Unable to grant LocalService read access: '+$path)}
  }
  & icacls.exe $data /grant '*S-1-5-19:(OI)(CI)M' /Q
  if($LASTEXITCODE -ne 0){throw 'Unable to grant monitor log access'}
  # Keep the same program, port and lab subnet restriction after DHCP changes.
  Set-NetFirewallRule -Name $ruleName -Enabled True -Direction Inbound -Action Allow -Profile Any -Protocol TCP -LocalPort 8765 -LocalAddress '10.70.14.0/23' -RemoteAddress '10.70.14.0/23' -Program $basePython -EdgeTraversalPolicy Block | Out-Null
  $action=New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "'+(Join-Path $PSScriptRoot 'start_monitor.ps1')+'" -Supervise') -WorkingDirectory $root
  $trigger=New-ScheduledTaskTrigger -AtStartup
  $trigger.Delay='PT20S'
  $servicePrincipal=New-ScheduledTaskPrincipal -UserId 'S-1-5-19' -LogonType ServiceAccount -RunLevel Limited
  $settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
  Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $servicePrincipal -Settings $settings -Description 'PC01 EPICS and web telemetry only. Flow output, triggers and acquisition unavailable. Runs before login.' -Force | Out-Null
  Export-ScheduledTask -TaskName $taskName | Set-Content -LiteralPath (Join-Path $data 'autostart_task.xml') -Encoding Unicode
  $startup='C:\Users\oh_intern\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup'
  $shell=New-Object -ComObject WScript.Shell
  $shortcut=$shell.CreateShortcut((Join-Path $startup 'Mothership Status.lnk'))
  $shortcut.TargetPath="$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
  $shortcut.Arguments='-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "'+(Join-Path $PSScriptRoot 'open_monitor.ps1')+'"'
  $shortcut.WorkingDirectory=$root
  $shortcut.IconLocation=(Join-Path $PSScriptRoot 'assets\mothership-8bit.ico')+',0'
  $shortcut.Description='Open read-only Mothership status after the boot service is ready'
  $shortcut.Save()
  # Graceful handover releases USB handles without sending output commands.
  if(Get-NetTCPConnection -State Listen -LocalPort 8765,6064 -ErrorAction SilentlyContinue){
    $before=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 5
    if($before.mode -ne 'hardware_monitor' -or $before.read_only -ne $true -or $before.hardware_enabled -ne $false){throw 'Refusing to stop an unexpected service'}
    $before | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $data 'before_autostart.json') -Encoding UTF8
    New-Item -ItemType File -Force -Path (Join-Path $data 'SHUTDOWN') | Out-Null
    $deadline=(Get-Date).AddSeconds(50)
    do {
      Start-Sleep -Seconds 1
      $listeners=@(Get-NetTCPConnection -State Listen -LocalPort 8765,6064 -ErrorAction SilentlyContinue)
    } while($listeners.Count -gt 0 -and (Get-Date) -lt $deadline)
    if($listeners.Count -gt 0){throw 'Existing monitor did not exit; no process was forcibly stopped'}
    Start-Sleep -Seconds 3
  }
  Start-ScheduledTask -TaskName $taskName
  $ready=$false
  $deadline=(Get-Date).AddSeconds(150)
  do {
    Start-Sleep -Seconds 2
    try {
      $state=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 3
      if($state.mode -eq 'hardware_monitor' -and $state.read_only -eq $true -and $state.hardware_enabled -eq $false){$ready=$true;break}
    } catch {}
  } while((Get-Date) -lt $deadline)
  if(-not $ready){throw 'Boot task registered but monitor health check failed; inspect task result and server logs'}
  $task=Get-ScheduledTask -TaskName $taskName
  if($task.State -ne 'Running'){throw 'Monitor is healthy but scheduled supervisor is not running'}
  $state | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath (Join-Path $data 'after_autostart.json') -Encoding UTF8
  $task | Select-Object TaskName,State,Principal,Triggers,Settings | ConvertTo-Json -Depth 6
  Write-Output 'AUTOSTART_READY_READ_ONLY'
} finally {Stop-Transcript}
