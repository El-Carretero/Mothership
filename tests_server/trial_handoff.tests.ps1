$ErrorActionPreference = 'Stop'
$deploy = Join-Path (Split-Path $PSScriptRoot -Parent) 'deploy_pc01'
foreach ($file in Get-ChildItem -LiteralPath $deploy -Filter '*.ps1') {
    $errors = $null
    $null = [Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$null, [ref]$errors)
    if ($errors.Count) { throw ($errors -join [Environment]::NewLine) }
}

. (Join-Path $deploy 'monitor_task_handoff.ps1')
# Capture the elevation request without calling Task Scheduler.
function Start-Process($FilePath, $WorkingDirectory, $ArgumentList, $Verb, [switch]$Wait, [switch]$PassThru) {
    if ($FilePath -ne (Join-Path ([Environment]::SystemDirectory) 'schtasks.exe') -or
        $WorkingDirectory -ne [Environment]::SystemDirectory -or $Verb -ne 'RunAs' -or
        $ArgumentList -ne $script:expected -or !$Wait -or !$PassThru) { throw 'Unexpected privilege request' }
    $script:calls++
    [pscustomobject]@{ ExitCode = $script:exitCode }
}
$script:calls = 0
$script:exitCode = 0
foreach ($op in 'Disable','Enable','Start') {
    $script:expected = if ($op -eq 'Start') { '/Run /TN Mothership-ReadOnly-Monitor' } else { "/Change /TN Mothership-ReadOnly-Monitor /$op" }
    Set-TrialMonitorTask $op
}
$script:exitCode = 1
try { Set-TrialMonitorTask Start; throw 'Task error was ignored' } catch {
    if ($_.Exception.Message -notmatch 'Start failed with exit code 1') { throw }
}
if ($script:calls -ne 4) { throw 'Expected four task utility calls' }
