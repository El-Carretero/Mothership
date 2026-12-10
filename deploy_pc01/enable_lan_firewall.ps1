param([Parameter(Mandatory=$true)][string]$PythonHome)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'lab_network.ps1')
$root=Split-Path -Parent $PSScriptRoot
$ruleName='Mothership-ReadOnly-Web-8765-Lab'
$python=Join-Path $PythonHome 'python.exe'
$address=@(Get-LabAddress)
Start-Transcript -Path (Join-Path $root 'monitor-data\lan_firewall_install.log') -Force
try {
  if(-not (Test-Path -LiteralPath $python)){throw 'Verified Python executable is missing'}
  if($address.Count -eq 0){throw 'Verified lab IP is missing'}
  $existing=Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
  if($existing){
    Set-NetFirewallRule -Name $ruleName -Enabled True -Direction Inbound -Action Allow -Profile Any -Protocol TCP -LocalPort 8765 -LocalAddress $address -RemoteAddress $labSubnet -Program $python -EdgeTraversalPolicy Block | Out-Null
  } else {
    New-NetFirewallRule -Name $ruleName -DisplayName 'Mothership read-only status (lab subnet)' -Enabled True -Direction Inbound -Action Allow -Profile Any -Protocol TCP -LocalPort 8765 -LocalAddress $address -RemoteAddress $labSubnet -Program $python -EdgeTraversalPolicy Block | Out-Null
  }
  Get-NetFirewallRule -Name $ruleName | Select-Object Name,Enabled,Direction,Action,Profile
  Get-NetFirewallRule -Name $ruleName | Get-NetFirewallAddressFilter | Select-Object LocalAddress,RemoteAddress
  Get-NetFirewallRule -Name $ruleName | Get-NetFirewallPortFilter | Select-Object Protocol,LocalPort
  Write-Output 'LAN_FIREWALL_READY'
} finally {Stop-Transcript}
