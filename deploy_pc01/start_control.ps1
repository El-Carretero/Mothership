param([Parameter(Mandatory=$true)][string]$Root,[switch]$Supervise)
$ErrorActionPreference='Stop'
$release=Split-Path -Parent $PSScriptRoot
$data=Join-Path $Root 'control-data'
$private=Join-Path $Root 'control-private'
$python=Join-Path $Root '.venv\Scripts\python.exe'
$deadline=(Get-Date).AddSeconds(120)
do {
  $addresses=@(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object {$_.IPAddress -match '^10\.70\.(14|15)\.\d+$' -and $_.AddressState -eq 'Preferred'} | Select-Object -ExpandProperty IPAddress)
  if($addresses.Count){break}
  Start-Sleep -Seconds 2
} while((Get-Date) -lt $deadline)
if(-not $addresses.Count){throw 'Lab network is not ready'}
if(Get-NetTCPConnection -State Listen -LocalPort 8765,8766,6064 -ErrorAction SilentlyContinue){throw 'Service ports already in use; refusing duplicate hardware ownership'}
$env:PYTHONPATH=$release
$env:PYTHONDONTWRITEBYTECODE='1'
$env:GENICAM_GENTL64_PATH='C:\Program Files\Allied Vision\Vimba X\cti'
$arguments=@('-m','epics_server','--control-config',('"'+(Join-Path $private 'control.json')+'"'),
  '--operator-key-file',('"'+(Join-Path $private 'operator.key')+'"'),
  '--tls-cert',('"'+(Join-Path $private 'server.pem')+'"'),'--tls-key',('"'+(Join-Path $private 'server-key.pem')+'"'),
  '--data-dir',('"'+$data+'"'),'--port','8766','--viewer-port','8765',
  '--web-host','0.0.0.0','--allow-host','20255566-p01','--allow-client-subnet','10.70.14.0/23')
foreach($address in $addresses){$arguments+=@('--allow-host',$address)}
$process=Start-Process -FilePath $python -WorkingDirectory $release -ArgumentList $arguments -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $data 'server.stdout.log') -RedirectStandardError (Join-Path $data 'server.stderr.log')
$null=$process.Handle
$process.Id | Set-Content -LiteralPath (Join-Path $data 'launcher.pid')
if($Supervise){$process.WaitForExit();$process.Refresh();exit $process.ExitCode}
