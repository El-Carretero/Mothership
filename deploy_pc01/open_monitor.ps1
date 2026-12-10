# User-login launcher: wait for the boot service before opening the status page.
$ErrorActionPreference='Stop'
$deadline=(Get-Date).AddMinutes(3)
do {
  try {
    $state=Invoke-RestMethod 'http://127.0.0.1:8765/api/state' -TimeoutSec 3
    if($state.read_only -eq $true -and $state.hardware_enabled -eq $false -and $state.mode -eq 'hardware_monitor'){
      Start-Process 'http://127.0.0.1:8765'
      exit 0
    }
  } catch {}
  Start-Sleep -Seconds 2
} while((Get-Date) -lt $deadline)
exit 1
