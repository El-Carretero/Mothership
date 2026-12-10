$ErrorActionPreference='Stop'
$root='C:\Users\oh_intern\Documents\Mothership_EPICS'
$ruleName='Mothership-ReadOnly-Web-8765-Lab'
$python='C:\Users\oh_intern\AppData\Local\Programs\Python\Python313\python.exe'
$address='10.70.15.156'
Start-Transcript -Path (Join-Path $root 'monitor-data\lan_firewall_install.log') -Force
try {
  if(-not (Test-Path -LiteralPath $python)){throw 'Verified Python executable is missing'}
  if(-not (Get-NetIPAddress -AddressFamily IPv4 | Where-Object {$_.IPAddress -eq $address})){throw 'Verified lab IP is missing'}
  $existing=Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
  if($existing){
    Set-NetFirewallRule -Name $ruleName -Enabled True -Direction Inbound -Action Allow -Profile Any -Protocol TCP -LocalPort 8765 -LocalAddress $address -RemoteAddress '10.70.14.0/23' -Program $python -EdgeTraversalPolicy Block | Out-Null
  } else {
    New-NetFirewallRule -Name $ruleName -DisplayName 'Mothership read-only status (lab subnet)' -Enabled True -Direction Inbound -Action Allow -Profile Any -Protocol TCP -LocalPort 8765 -LocalAddress $address -RemoteAddress '10.70.14.0/23' -Program $python -EdgeTraversalPolicy Block | Out-Null
  }
  Get-NetFirewallRule -Name $ruleName | Select-Object Name,Enabled,Direction,Action,Profile
  Get-NetFirewallRule -Name $ruleName | Get-NetFirewallAddressFilter | Select-Object LocalAddress,RemoteAddress
  Get-NetFirewallRule -Name $ruleName | Get-NetFirewallPortFilter | Select-Object Protocol,LocalPort
  Write-Output 'LAN_FIREWALL_READY'
} finally {Stop-Transcript}
