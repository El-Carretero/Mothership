param([switch]$Supervise)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$data=Join-Path $root 'monitor-data'
if(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue){
  $state=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 5
  if($state.mode -eq 'hardware_monitor' -and $state.read_only -eq $true -and $state.hardware_enabled -eq $false){
    if($Supervise){throw 'Monitor is already running outside this scheduled task; stop it before starting the task.'}
    Write-Output 'Read-only Mothership monitor is already running.'
    exit 0
  }
  throw 'Port 8765 is used by a different service.'
}
New-Item -ItemType Directory -Force -Path $data | Out-Null
$python=Join-Path $root '.venv\Scripts\python.exe'
$config=Join-Path $PSScriptRoot 'monitor_config.json'
# DHCP can change the lab address across boots. Wait for an address in the
# explicitly approved subnet; never open an equipment or public subnet.
$deadline=(Get-Date).AddSeconds(120)
do {
  $labAddresses=@(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object {$_.IPAddress -match '^10\.70\.(14|15)\.\d+$' -and $_.AddressState -eq 'Preferred'} |
    Select-Object -ExpandProperty IPAddress)
  if($labAddresses.Count -gt 0){break}
  Start-Sleep -Seconds 2
} while((Get-Date) -lt $deadline)
if($labAddresses.Count -eq 0){throw 'No approved lab-network address; the scheduled task will retry.'}
$arguments=@('-m','epics_server','--monitor-config',('"'+$config+'"'),'--data-dir',('"'+$data+'"'),
  '--web-host','0.0.0.0','--allow-host','20255566-p01','--allow-client-subnet','10.70.14.0/23')
foreach($address in $labAddresses){$arguments+=@('--allow-host',$address)}
$env:PYTHONDONTWRITEBYTECODE='1'
$process=Start-Process -FilePath $python -WorkingDirectory $root -ArgumentList $arguments -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $data 'server.stdout.log') -RedirectStandardError (Join-Path $data 'server.stderr.log')
$null=$process.Handle
$process.Id | Set-Content -LiteralPath (Join-Path $data 'launcher.pid')
Write-Output ('Read-only EPICS launcher PID='+$process.Id)
Write-Output 'PC01 screen: http://127.0.0.1:8765'
foreach($address in $labAddresses){Write-Output ('Lab network screen: http://'+$address+':8765')}
if($Supervise){
  # Keep Task Scheduler attached to the server lifetime. An unexpected child
  # exit propagates a failure so its restart policy can recover the IOC + web.
  $process.WaitForExit()
  $process.Refresh()
  if($null -eq $process.ExitCode){throw 'Unable to read server exit status'}
  exit $process.ExitCode
}
