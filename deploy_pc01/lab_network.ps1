# Read machine-level settings so LocalService and interactive setup use the same network.
$labSubnet = [Environment]::GetEnvironmentVariable('MOTHERSHIP_LAB_SUBNET', 'Machine')
if ($labSubnet -notmatch '^([0-9]+(?:\.[0-9]+){3})/([0-9]{1,2})$') {
  throw 'Set MOTHERSHIP_LAB_SUBNET to the approved private IPv4 network in CIDR notation.'
}
$network = [Net.IPAddress]::Parse($Matches[1])
if ($network.ToString() -ne $Matches[1]) { throw 'Use dotted decimal IPv4 notation.' }
$prefix = [int]$Matches[2]
$netBytes = $network.GetAddressBytes()
$private = ($netBytes[0] -eq 10 -and $prefix -ge 8) -or
           ($netBytes[0] -eq 172 -and $netBytes[1] -ge 16 -and $netBytes[1] -le 31 -and $prefix -ge 12) -or
           ($netBytes[0] -eq 192 -and $netBytes[1] -eq 168 -and $prefix -ge 16)
if (!$private -or $prefix -gt 32) { throw 'A private IPv4 subnet is required.' }
$masks = @(foreach ($i in 0..3) {
  $bits = [Math]::Min(8, [Math]::Max(0, $prefix - 8 * $i))
  (255 -shl (8 - $bits)) -band 255
})
foreach ($i in 0..3) {
  if (($netBytes[$i] -band $masks[$i]) -ne $netBytes[$i]) { throw 'Use a canonical network address.' }
}
function Get-LabAddress {
  foreach ($nic in Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred -ErrorAction Stop) {
    $bytes = ([Net.IPAddress]::Parse($nic.IPAddress)).GetAddressBytes()
    $matchesNetwork = $true
    foreach ($i in 0..3) {
      if (($bytes[$i] -band $masks[$i]) -ne $netBytes[$i]) { $matchesNetwork = $false; break }
    }
    if ($matchesNetwork) { $nic.IPAddress }
  }
}
