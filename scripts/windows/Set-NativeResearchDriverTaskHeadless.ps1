# Replace the action of the existing native-driver task in place.
[CmdletBinding(SupportsShouldProcess)]
param(
  [Parameter(Mandatory = $true)][string]$LauncherPath,
  [Parameter(Mandatory = $true)][string]$PythonwPath
)

$ErrorActionPreference = "Stop"
$taskName = "Nerelan jev native research driver"
$taskPath = "\"
$launcher = Get-Item -LiteralPath $LauncherPath
$python = Get-Item -LiteralPath $PythonwPath
if ($launcher.PSIsContainer -or $launcher.Name -ine "start-driver.cmd") {
  throw "Expected the existing start-driver.cmd launcher."
}
if ($python.PSIsContainer -or $python.Name -ine "pythonw.exe") {
  throw "Expected the existing pythonw.exe executable."
}
$runner = Join-Path $PSScriptRoot "run_native_research_driver.py"
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) {
  throw "Native research driver runner is missing."
}

$task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath
$actions = @($task.Actions)
if ($actions.Count -ne 1) {
  throw "Expected a single native research driver action."
}
$current = $actions[0]
$arguments = '"{0}" "{1}"' -f $runner, $launcher.FullName
if ($current.Execute -ieq $python.FullName -and $current.Arguments -ceq $arguments -and
    $current.WorkingDirectory -ieq $launcher.DirectoryName) {
  return
}
if ($current.Execute -ine $launcher.FullName -or $current.Arguments) {
  throw "The registered action differs from the direct launcher."
}
if ($task.State -eq "Running") {
  throw "The scheduled launcher is currently running."
}
$action = New-ScheduledTaskAction -Execute $python.FullName -Argument $arguments `
  -WorkingDirectory $launcher.DirectoryName
if ($PSCmdlet.ShouldProcess($taskName, "Replace the direct action with a no-console invocation")) {
  Set-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Action $action | Out-Null
}
