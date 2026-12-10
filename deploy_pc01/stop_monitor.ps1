$root=Split-Path -Parent $PSScriptRoot
$data=Join-Path $root 'monitor-data'
if(Test-Path -LiteralPath $data){New-Item -ItemType File -Force -Path (Join-Path $data 'SHUTDOWN') | Out-Null}
Write-Output 'Requested monitor shutdown; no hardware output commands are sent.'
