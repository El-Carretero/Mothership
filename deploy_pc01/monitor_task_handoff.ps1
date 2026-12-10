# Only the Windows task utility receives elevation. The launcher and Python stay
# in the operator's standard session, including file checks, logs and shutdown.
function Set-TrialMonitorTask {
  param([Parameter(Mandatory)][ValidateSet('Disable','Enable','Start')][string]$Operation)

  $arguments = switch ($Operation) {
    'Disable' { '/Change /TN Mothership-ReadOnly-Monitor /Disable' }
    'Enable'  { '/Change /TN Mothership-ReadOnly-Monitor /Enable' }
    'Start'   { '/Run /TN Mothership-ReadOnly-Monitor' }
  }
  $system = [Environment]::SystemDirectory
  $result = Start-Process -FilePath (Join-Path $system 'schtasks.exe') -ArgumentList $arguments -WorkingDirectory $system -Verb RunAs -Wait -PassThru
  if ($result.ExitCode -ne 0) {
    throw "Monitor task $Operation failed with exit code $($result.ExitCode)"
  }
}
