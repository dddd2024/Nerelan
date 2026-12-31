<#
.SYNOPSIS
  Start the reverse-agent Platform V2 one-command local stack.

.DESCRIPTION
  Starts, health-checks, and reports three loopback services:
    - Frontend        : http://127.0.0.1:4173
    - Task API        : http://127.0.0.1:8766
    - Model Control   : http://127.0.0.1:8765

  dev-up does NOT install packages, does NOT print secrets, and does NOT
  invoke any model. It only starts the existing local service entry points.

  dev-up is idempotent: repeated runs against the same RepoDir reuse a healthy
  recorded stack, repair a partial/unhealthy/config-drifted one by stopping
  only verified owned children, and fail closed when ports are held by
  unknown processes. With -OpenOnly, a desktop open may start a fresh stack or
  reuse an existing healthy stack, but must not stop previously recorded owned
  children just to repair or reopen it. The runtime directory always derives
  from the resolved RepoDir (blank RepoDir means the script directory), never
  from the caller's working directory or a previous runtime value.

  RepoDir  = trusted service host (frontend/node_modules, .platform_v1_runtime).
  SourceDir = repository exposed to agent executors via REVERSE_AGENT_REPO_DIR.
  When SourceDir is omitted or blank it deterministically equals resolved RepoDir.

  Process-tree ownership: each child is recorded with its exact PID, expected
  executable, and start time. On failure dev-up cleans up only the exact PIDs
  started by that invocation. No image-wide or name-wide kill is ever used.

.EXAMPLE
  .\dev-up.ps1 -RepoDir F:\repo -SourceDir F:\source -OpenCodeModel sensetime/sensenova-6.7-flash-lite -NoBrowser

.NOTES
  Only writes runtime metadata under .platform_v1_runtime/.
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory = $false)]
  [string]$RepoDir = "",
  [Parameter(Mandatory = $false)]
  [string]$SourceDir = "",
  [Parameter(Mandatory = $false)]
  [string]$OpenCodeModel = "sensetime/sensenova-6.7-flash-lite",
  [Parameter(Mandatory = $false)]
  [int]$FrontendPort = 4173,
  [Parameter(Mandatory = $false)]
  [int]$TaskApiPort = 8766,
  [Parameter(Mandatory = $false)]
  [int]$ModelControlPort = 8765,
  [Parameter(Mandatory = $false)]
  [ValidateRange(30, 1800)]
  [int]$TrustedClientReadySeconds = 240,
  [Parameter(Mandatory = $false)]
  [switch]$NoBrowser,
  [Parameter(Mandatory = $false)]
  [switch]$OpenOnly
)

$ErrorActionPreference = "Stop"

$FrontendUrl = "http://127.0.0.1:${FrontendPort}"
$TaskApiUrl = "http://127.0.0.1:${TaskApiPort}"
$ModelControlUrl = "http://127.0.0.1:${ModelControlPort}"

$script:startedChildren = New-Object System.Collections.Generic.List[object]
$script:runtimeDir = ""

function Resolve-InputPath([string]$candidate) {
  $resolved = Resolve-Path -LiteralPath $candidate -ErrorAction SilentlyContinue
  if ($resolved) { return $resolved.Path }
  return $candidate
}

function Get-InvalidDirReason([string]$candidate, [string]$label) {
  if ([string]::IsNullOrWhiteSpace($candidate)) {
    return "${label} is empty or whitespace: '${candidate}'"
  }
  # Fixed Windows-invalid path character set: control characters plus " < > * | ?.
  # [System.IO.Path]::GetInvalidPathChars() is platform-dependent (quotes and
  # pipes are legal on Linux), but dev-up is the Windows bootstrap and the
  # observed New-Item failure came from embedded quotes, so rejection must be
  # deterministic under both Windows powershell and pwsh.
  if ($candidate -match '[\x00-\x1F"<>*|?]') {
    return "${label} contains an invalid filesystem character: '${candidate}'"
  }
  $segments = @($candidate -split "[\\/]")
  if ($segments -contains ".platform_v1_runtime") {
    return "${label} must not point inside .platform_v1_runtime: '${candidate}'"
  }
  return $null
}

function Stop-Owned-Children {
  $cleanupResults = @()
  foreach ($child in $script:startedChildren) {
    if ($child.stop_diagnostics -and $child.stop_diagnostics.completed) {
      $diagnostic = $child.stop_diagnostics
    } else {
      $root = if ($child.handle -and -not $child.handle.HasExited) { $child.handle } else { $null }
      $diagnostic = Invoke-OwnedTreeStop $root $child
      $child.stop_diagnostics = $diagnostic
    }
    $cleanupResults += [ordered]@{
      name = $child.name; pid = $child.pid; expected_exe = $child.expected_exe
      start_time = $child.start_time; wrapped = $child.wrapped; job_name = $child.job_name
      outcome = if ($diagnostic.completed) { "stopped" } else { "stop_failed" }
      stop_diagnostics = $diagnostic
    }
  }
  if ($cleanupResults.Count -gt 0) {
    # Retain failed groups for an explicit dev-down retry, even if root exited.
    [ordered]@{ repo_dir = $repoDir; source_dir = $sourceDir; children = @($cleanupResults) } |
      ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $script:runtimeDir "devup_pids.json") -Encoding UTF8
  }
}

function Fail-Closed([string]$msg) {
  Stop-Owned-Children
  $logBase = if ($script:runtimeDir) { $script:runtimeDir } else { Join-Path $PSScriptRoot ".platform_v1_runtime" }
  try { New-Item -ItemType Directory -Path $logBase -Force | Out-Null } catch {}
  Add-Content -LiteralPath (Join-Path $logBase "devup.fail.log") -Value "[FAIL] ${msg}" -Encoding UTF8 -ErrorAction SilentlyContinue
  Write-Error "dev-up: ${msg}"
  exit 1
}

function Find-Executable([string]$name) {
  $searchExts = @()
  foreach ($suffix in (($env:PATHEXT -split ";") + @(".cmd", ".ps1", ".bat", ".exe", ".com"))) {
    if ([string]::IsNullOrWhiteSpace($suffix)) { continue }
    $ext = if ($suffix.StartsWith('.')) { $suffix } else { ".$suffix" }
    if ($ext -notin $searchExts) { $searchExts += $ext }
  }
  $searchExts += ""
  $cwd = (Get-Location).Path
  $candidates = @($env:PATH -split ";") + @($cwd)
  foreach ($dir in $candidates) {
    if ([string]::IsNullOrWhiteSpace($dir)) { continue }
    # File.Exists avoids a PowerShell provider lookup for every PATH x PATHEXT miss.
    $base = $dir.Trim('"')
    if (![IO.Path]::IsPathRooted($base)) { $base = [IO.Path]::Combine($cwd, $base) }
    foreach ($ext in $searchExts) {
      $candidate = [IO.Path]::Combine($base, "$name$ext")
      if ([IO.File]::Exists($candidate)) { return (Get-Item -LiteralPath $candidate).FullName }
    }
  }

  $found = Get-Command -Name $name -CommandType Application, Filter, Function, Cmdlet, ExternalScript -ErrorAction SilentlyContinue
  if ($found) {
    if ($found -is [array] -and $found.Length -gt 0) { $found = $found[0] }
    return $found.Source
  }
  return $null
}

function Is-PortInUse([int]$port) {
  # A closed loopback connection can take 700 ms on Windows. Inspect
  # listeners instead, including wildcard binds that can occupy this port.
  foreach ($ep in [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()) {
    if ($ep.Port -eq $port -and ($ep.Address.Equals([Net.IPAddress]::Loopback) -or
        $ep.Address.Equals([Net.IPAddress]::Any) -or $ep.Address.Equals([Net.IPAddress]::IPv6Any) -or
        ($ep.Address.IsIPv4MappedToIPv6 -and $ep.Address.MapToIPv4().Equals([Net.IPAddress]::Loopback)))) { return $true }
  }
  return $false
}

function Get-PortProcess([int]$port) {
  try {
    if (("NerelanOwnedJob" -as [type]) -and [NerelanOwnedJob].GetMethod("LoopbackPid")) {
      $owner = [NerelanOwnedJob]::LoopbackPid($port)
      if ($owner) { return $owner }
      return $null
    }
    $owners = @(Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $port -State Listen -ErrorAction Stop)
    if ($owners.Count -eq 1) { return $owners[0].OwningProcess }
  } catch { return $null }
  return $null
}

function Start-ServiceProcess(
  [string]$name,
  [string]$cmd,
  [object[]]$serviceArgs,
  [hashtable]$env,
  [string]$cwd,
  [string]$logDir
) {
  $argString = ($serviceArgs -join " ")
  $logFile = Join-Path $logDir "${name}.log"

  if ($cmd -match '\.ps1$') {
    $pwsh = Get-Command "powershell.exe" -ErrorAction SilentlyContinue
    $pwshPath = if ($pwsh) { $pwsh.Source } else { "powershell.exe" }
    $inner = "`"$pwshPath`" -NoProfile -NonInteractive -NoLogo -File `"$cmd`" $argString"
  } else {
    $inner = "`"$cmd`" $argString"
  }

  # Native creation passes bInheritHandles=false, preserving caller pipe EOF.
  # Suspend before assigning the kernel job so no descendant predates binding.
  # Environment remains isolated in the wrapper; service stdio goes to its log.
  $setEnv = @()
  foreach ($kv in $env.GetEnumerator()) {
    $setEnv += "set `"$($kv.Key)=$($kv.Value)`""
  }
  $wrappedCommand = (@($setEnv) + @("$inner > `"${logFile}`" 2>&1")) -join " && "

  try {
    $launch = [NerelanOwnedJob]::Start((Join-Path $env:SystemRoot "System32\cmd.exe"), "/s /c `"$wrappedCommand`"", $cwd)
    $proc = $launch.Process
  } catch {
    Stop-Owned-Children
    Fail-Closed "service '${name}' (${cmd} ${argString}) failed to start: $($_.Exception.Message)"
  }

  Set-Content -LiteralPath (Join-Path $logDir "${name}.pid") -Value $proc.Id -Encoding UTF8 | Out-Null

  $script:startedChildren.Add([ordered]@{
    name = $name
    pid = $proc.Id
    expected_exe = "cmd.exe"
    start_time = $proc.StartTime.ToString("o")
    cmd = $cmd
    serviceArgs = $argString
    wrapped = $true
    job_name = $launch.JobName
    keeper_pid = $launch.KeeperPid
    keeper_start_time = $launch.KeeperStartTime
    handle = $proc
  })

  Write-Host "dev-up: ${name} started pid=$($proc.Id)"
  return $proc
}

function Wait-ServiceReady(
  [string]$url,
  [int]$attempts = 40,
  [int]$intervalMs = 500
) {
  for ($i = 0; $i -lt $attempts; $i++) {
    try {
      $resp = Invoke-WebRequest -UseBasicParsing -Method Get -Uri $url -TimeoutSec 2 -ErrorAction SilentlyContinue
      if ($resp -and $resp.StatusCode -and
          ($resp.StatusCode -eq 200 -or $resp.StatusCode -eq 204 -or
           $resp.StatusCode -eq 301 -or $resp.StatusCode -eq 302 -or
           $resp.StatusCode -eq 400 -or $resp.StatusCode -eq 404 -or
           $resp.StatusCode -eq 405 -or $resp.StatusCode -eq 406)) {
        return $true
      }
    } catch {}
    Start-Sleep -Milliseconds $intervalMs
  }
  return $false
}

function Get-HostCheckout {
  # Observe only the launcher host. Never follow an inherited Git override or parent repo.
  $unknown = @{ head = "UNKNOWN"; clean = $null }
  if ($env:GIT_DIR -or $env:GIT_WORK_TREE -or $env:GIT_INDEX_FILE -or $env:GIT_COMMON_DIR) { return $unknown }
  try {
    if (-not (Test-Path -LiteralPath (Join-Path $repoDir ".git"))) { return $unknown }
    $gitExe = (Get-Command git.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    if (-not $gitExe) { return $unknown }
    $options = @("--no-optional-locks", "-C", $repoDir, "-c", "core.fsmonitor=false")
    $root = & $gitExe @options rev-parse --is-inside-work-tree --show-prefix 2>$null
    if ($LASTEXITCODE -ne 0 -or ($root -join "") -cne "true") { return $unknown }
    $head = & $gitExe @options rev-parse --verify "HEAD^{commit}" 2>$null
    if ($LASTEXITCODE -ne 0 -or $head -notmatch '^[0-9a-f]{40}$') { return $unknown }
    $unknown.head = $head
    $changes = & $gitExe @options status --porcelain=v1 --untracked-files=no --ignore-submodules=untracked 2>$null
    if ($LASTEXITCODE -ne 0) { return $unknown }
    return @{ head = $head; clean = ($null -eq $changes) }
  } catch { return $unknown }
}

function Assert-HostCheckout($state) {
  $checkout = Get-HostCheckout
  $started = [string]$state.checkout_revision_at_start
  if ($started -match '^[0-9a-f]{40}$' -and $checkout.head -ne "UNKNOWN" -and $started -ne $checkout.head) {
    Fail-Closed "host checkout changed: started at $started, now $($checkout.head). Existing processes retained. When idle, run dev-down.ps1 then dev-up.ps1 with the same options."
  }
  if ($started -notmatch '^[0-9a-f]{40}$' -or $state.checkout_tracked_clean_at_start -ne $true -or !$checkout.clean) {
    Write-Warning "dev-up: host checkout revision UNKNOWN or tracked changes present. Runtime version not verified."
  }
}

function Write-StackSummary {
  Write-Output "Model Control: ${ModelControlUrl}"
  Write-Output "Task API:      ${TaskApiUrl}"
  Write-Output "Frontend:      ${FrontendUrl}"
  Write-Output "Installed CLIs:    $($agentCliPaths.Keys -join ', ')"
  foreach ($tool in $agentCliPaths.GetEnumerator()) {
    Write-Output "  $($tool.Key): $($tool.Value)"
  }
  Write-Output "Coordinator:   enabled (requires an owner-activated window)"
  if ($opencode) { Write-Output "OpenCode model: ${effectiveOpenCodeModel}" }
  Write-Output "Runtime state: ${pidFile}"
}

# RepoDir is the trusted service host: frontend/node_modules and runtime.
# SourceDir is the repository exposed to agent executors via REVERSE_AGENT_REPO_DIR.
# Blank/absent SourceDir deterministically falls back to resolved RepoDir (V3-F2).
# Blank/absent RepoDir deterministically resolves to the script directory, never
# the caller's current working directory, so the runtime directory is identical
# across repeated executions (idempotency).
if ([string]::IsNullOrWhiteSpace($RepoDir)) {
  $repoDir = $PSScriptRoot
} else {
  $repoDir = Resolve-InputPath $RepoDir
}
if ([string]::IsNullOrWhiteSpace($SourceDir)) {
  $sourceDir = $repoDir
} else {
  $sourceDir = Resolve-InputPath $SourceDir
}

$runtimeDir = Join-Path $repoDir ".platform_v1_runtime"
$pidFile = Join-Path $runtimeDir "devup_pids.json"
$script:runtimeDir = $runtimeDir

$repoDirRejection = Get-InvalidDirReason -candidate $repoDir -label "RepoDir"
if ($repoDirRejection) { Fail-Closed $repoDirRejection }
$sourceDirRejection = Get-InvalidDirReason -candidate $sourceDir -label "SourceDir"
if ($sourceDirRejection) { Fail-Closed $sourceDirRejection }

foreach ($portParam in @($FrontendPort, $TaskApiPort, $ModelControlPort)) {
  if ($portParam -lt 1 -or $portParam -gt 65535) {
    Fail-Closed "port ${portParam} is outside the valid range 1-65535"
  }
}
if ($FrontendPort -eq $TaskApiPort -or $FrontendPort -eq $ModelControlPort -or $TaskApiPort -eq $ModelControlPort) {
  Fail-Closed "service ports must be distinct: ${FrontendPort}/${TaskApiPort}/${ModelControlPort}"
}

. (Join-Path $PSScriptRoot "dev-down.ps1") -RepoDir $repoDir -FunctionsOnly
Initialize-OwnedJobType

New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null

# Startup state reconciliation: a healthy recorded stack is reused; a partial,
# unhealthy or config-drifted one is repaired by stopping only verified owned
# children; unknown port occupants keep the fail-closed refusal below.
function Compare-ProcessStartTime([object]$recordedStartTimeStr, [datetime]$actualStartTime) {
  if ([string]::IsNullOrWhiteSpace($recordedStartTimeStr)) { return $false }
  if ($recordedStartTimeStr -is [datetime]) { $recordedStartTimeStr = $recordedStartTimeStr.ToString("o") }
  $recorded = $null
  try {
    $parsed = [datetime]::MinValue
    if (-not [datetime]::TryParse($recordedStartTimeStr, [ref]$parsed)) { return $false }
    $recorded = $parsed
    if ($recorded.Kind -eq [System.DateTimeKind]::Unspecified) {
      $recorded = [datetime]::SpecifyKind($recorded, [System.DateTimeKind]::Utc)
    }
    $recordedUtc = $recorded.ToUniversalTime()
  } catch { return $false }
  try { $actualUtc = $actualStartTime.ToUniversalTime() } catch { return $false }
  $diffMs = [math]::Abs(($recordedUtc - $actualUtc).TotalMilliseconds)
  return $diffMs -le 100
}

function Test-RecordedChildOwned([object]$child) {
  if (-not $child -or -not $child.pid) { return $false }
  $proc = Get-Process -Id $child.pid -ErrorAction SilentlyContinue
  if (-not $proc) {
    if (-not $child.wrapped -or -not $child.job_name) { return $false }
    $job = [IntPtr]::Zero
    try {
      $recorded = if ($child.start_time -is [datetime]) { $child.start_time } else { [datetime]::Parse([string]$child.start_time, [cultureinfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::RoundtripKind) }
      $prefix = "Local\Nerelan-devup-$($child.pid)-$($recorded.ToUniversalTime().ToFileTimeUtc())-"
      if ($child.job_name -cnotmatch ('^' + [regex]::Escape($prefix) + '[0-9a-f]{32}$')) { return $false }
      $job = [NerelanOwnedJob]::Open($child.job_name)
      return ($job -ne [IntPtr]::Zero)
    } catch { return $false }
    finally { if ($job -ne [IntPtr]::Zero) { [NerelanOwnedJob]::Close($job) } }
  }
  $actualExe = $null
  try { $actualExe = [System.IO.Path]::GetFileName($proc.MainModule.FileName) } catch { return $false }
  $wrapped = if ($child.PSObject.Properties.Name -contains "wrapped") { [bool]$child.wrapped } else { $false }
  $expectedExe = if ($child.expected_exe) { [string]$child.expected_exe } else { $null }
  $identityOk = $false
  if ($wrapped -and $actualExe -eq "cmd.exe") {
    $identityOk = $true
  } elseif ($expectedExe -and $actualExe -eq $expectedExe) {
    $identityOk = $true
  }
  if (-not $identityOk) { return $false }
  $recordedStart = if ($child.PSObject.Properties.Name -contains "start_time") { $child.start_time } else { $null }
  if (-not (Compare-ProcessStartTime $recordedStart $proc.StartTime)) { return $false }
  if ($wrapped -and -not (Test-RecordedJobReady $child $proc)) { return $false }
  return $true
}

function Test-RecordedJobReady([object]$child, [System.Diagnostics.Process]$root) {
  $job = [IntPtr]::Zero
  $keeper = $null
  try {
    if (-not $child.job_name -or -not $child.keeper_pid -or -not $child.keeper_start_time) { return $false }
    $recorded = if ($child.start_time -is [datetime]) { $child.start_time } else { [datetime]::Parse([string]$child.start_time, [cultureinfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::RoundtripKind) }
    $birth = $recorded.ToUniversalTime().ToFileTimeUtc()
    $prefix = "Local\Nerelan-devup-$($child.pid)-${birth}-"
    if ($child.job_name -cnotmatch ('^' + [regex]::Escape($prefix) + '[0-9a-f]{32}$')) { return $false }
    if ($root.Id -ne $child.pid -or [NerelanOwnedJob]::Creation($root) -ne $birth) { return $false }
    $job = [NerelanOwnedJob]::Open($child.job_name)
    if ($job -eq [IntPtr]::Zero -or -not [NerelanOwnedJob]::Contains($job, $root)) { return $false }
    $keeper = Get-Process -Id $child.keeper_pid -ErrorAction Stop
    $null = $keeper.Handle
    if ($keeper.HasExited -or $keeper.MainModule.FileName -ine (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe')) { return $false }
    $keeperBirth = if ($child.keeper_start_time -is [datetime]) { $child.keeper_start_time } else { [datetime]::Parse([string]$child.keeper_start_time, [cultureinfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::RoundtripKind) }
    return ([NerelanOwnedJob]::Creation($keeper) -eq $keeperBirth.ToUniversalTime().ToFileTimeUtc() -and [NerelanOwnedJob]::Contains($job, $keeper))
  } catch { return $false }
  finally {
    if ($keeper) { $keeper.Dispose() }
    if ($job -ne [IntPtr]::Zero) { [NerelanOwnedJob]::Close($job) }
  }
}

function Stop-VerifiedChild([object]$child) {
  # Revalidate at the operation boundary, then retain the exact process handle.
  if (-not (Test-RecordedChildOwned $child)) { Fail-Closed "recorded child identity changed before stop" }
  $proc = Get-Process -Id $child.pid -ErrorAction SilentlyContinue
  if ($proc) {
    $null = $proc.Handle
    if (-not (Compare-ProcessStartTime $child.start_time $proc.StartTime)) { Fail-Closed "recorded child identity changed before stop" }
    $actualExe = [System.IO.Path]::GetFileName($proc.MainModule.FileName)
    if (($child.wrapped -and $actualExe -ne "cmd.exe") -or (-not $child.wrapped -and $actualExe -ne $child.expected_exe)) { Fail-Closed "recorded child executable changed before stop" }
  } elseif (-not $child.wrapped) { Fail-Closed "recorded child exited before stop" }
  if ($child.wrapped) {
    $diagnostic = Invoke-OwnedTreeStop $proc $child
    # Commit this group's real result before another group or later step runs.
    $child | Add-Member -NotePropertyName stop_diagnostics -NotePropertyValue $diagnostic -Force
    $runtimeState | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $pidFile -Encoding UTF8
    if (-not $diagnostic.completed) {
      Fail-Closed "recorded child stop incomplete: $($diagnostic.error)"
    }
    Write-Output "dev-up: stop method=$($diagnostic.stop_method) active_remaining=$($diagnostic.active_remaining)"
  } else {
    $proc.Kill()
    if (-not $proc.WaitForExit(5000)) { Fail-Closed "recorded child did not exit" }
  }
}

function Test-StackHealthy {
  if (-not (Wait-ServiceReady -url "$ModelControlUrl/api/model-profiles" -attempts 8 -intervalMs 250)) { return $false }
  if (-not (Wait-ServiceReady -url "${TaskApiUrl}/api/health" -attempts 8 -intervalMs 250)) { return $false }
  if (-not (Wait-ServiceReady -url "$FrontendUrl/" -attempts 8 -intervalMs 250)) { return $false }
  $launchId = [string]$runtimeState.client_reopen_id
  if ($NoBrowser -or (Test-TrustedClientReady $launchId)) { return $true }
  if (-not $launchId) { return $false } # Legacy receipt or headless host.
  if (-not (Request-TrustedClientReopen $launchId)) {
    Fail-Closed "Could not reopen the client safely. Existing services and tasks were left running. Check the launcher version and try again."
  }
  return $true
}

function Get-OwnedListener([int]$port, [string]$service) {
  $children = @($runtimeState.children | Where-Object { $_.name -eq $service })
  if ($children.Count -ne 1 -or -not (Test-RecordedChildOwned $children[0])) { return $null }
  $job = [NerelanOwnedJob]::Open($children[0].job_name)
  if ($job -eq [IntPtr]::Zero) { return $null }
  $listener = $null
  try {
    $listener = Get-Process -Id (Get-PortProcess $port) -ErrorAction Stop
    if ([NerelanOwnedJob]::Contains($job, $listener) -and -not $listener.HasExited) { return $listener.Id }
  } finally {
    if ($listener) { $listener.Dispose() }
    [NerelanOwnedJob]::Close($job)
  }
}

function Request-TrustedClientReopen([string]$launchId) {
  # The signal only asks this host to open its own client. No URL or capability
  # travels with it. Never restart the services on a missing acknowledgement.
  try {
    $checkout = Get-HostCheckout
    if ($launchId -cnotmatch '^[0-9a-f]{32}$' -or $checkout.clean -ne $true -or
        $runtimeState.checkout_tracked_clean_at_start -ne $true -or
        $checkout.head -ne $runtimeState.checkout_revision_at_start) { return $false }
    $meta = Get-Content -LiteralPath (Resolve-TrustedClientMetadataPath $launchId) -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($meta.client_reopen_id -cne $launchId -or -not $meta.client_ui_enabled -or
        $meta.task_api_url -ne $TaskApiUrl -or $meta.model_control_url -ne $ModelControlUrl -or
        $runtimeState.metadata.frontend_url -ne $FrontendUrl) { return $false }
    $hostPid = Get-OwnedListener $TaskApiPort "combined-trusted-host"
    if (-not $hostPid -or $hostPid -ne (Get-PortProcess $ModelControlPort) -or
        -not (Get-OwnedListener $FrontendPort "frontend-vite")) { return $false }
    $signal = [Threading.EventWaitHandle]::OpenExisting("Local\Nerelan-reopen-$hostPid-$launchId")
    try { if (-not $signal.Set()) { return $false } } finally { $signal.Dispose() }
    $until = [DateTime]::UtcNow.AddSeconds(30)
    do {
      Start-Sleep -Milliseconds 200
      if (Test-TrustedClientReady $launchId) { return $true }
    } while ([DateTime]::UtcNow -lt $until)
  } catch { return $false }
  return $false
}

function Resolve-TrustedClientMetadataPath([string]$forLaunch) {
  # The actual TrustedHost writes its metadata under TASK_DB_DIR when that
  # trusted override is set; dev-up's own PID log stays under repo runtime.
  $dir = $script:runtimeDir
  if (-not [string]::IsNullOrWhiteSpace($env:REVERSE_AGENT_TASK_DB_DIR)) {
    # PowerShell's location need not update .NET's process cwd. Resolve using
    # the real TrustedHost child cwd, including drive/root-relative paths.
    $priorCwd = [Environment]::CurrentDirectory
    try {
      [Environment]::CurrentDirectory = $repoDir
      $dir = [System.IO.Path]::GetFullPath($env:REVERSE_AGENT_TASK_DB_DIR)
    } finally {
      [Environment]::CurrentDirectory = $priorCwd
    }
  } elseif ($forLaunch -and $runtimeState.client_reopen_id -ceq $forLaunch -and
      $runtimeState.client_metadata_external -eq $true -and
      [string]::IsNullOrWhiteSpace($env:REVERSE_AGENT_TASK_DB_PATH)) {
    # Explorer does not inherit the logon host's private environment. Only
    # consult this launcher's status for the already-owned, matching launch.
    return (Join-Path $dir "Nerelan-client-status.json")
  }
  return (Join-Path $dir "trusted_host_meta.json")
}

function Test-TrustedClientReady([string]$launchId, [ref]$startupExited = $null) {
  try {
    $clientMeta = Get-Content -LiteralPath (Resolve-TrustedClientMetadataPath $launchId) -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($launchId -and $clientMeta.client_reopen_id -cne $launchId) { return $false }
    # A fresh launch ID and an explicit null PID identify this launch's
    # closed client. Missing or incomplete metadata still waits as before.
    if ($null -ne $startupExited -and $launchId -and $env:VITE_NERELAN_DAILY_SHA -and
        $clientMeta.client_ui_enabled -eq $true -and $clientMeta.client_ui_ready -eq $false -and
        $clientMeta.PSObject.Properties['client_process_pid'] -and $null -eq $clientMeta.client_process_pid) {
      $startupExited.Value = $true
    }
    if (-not $clientMeta.client_ui_enabled -or -not $clientMeta.client_ui_ready -or -not $clientMeta.client_process_pid) { return $false }
    $clientProcess = Get-Process -Id ([int]$clientMeta.client_process_pid) -ErrorAction Stop
    if ([string]$clientProcess.StartTime.ToUniversalTime().ToFileTimeUtc() -ne [string]$clientMeta.client_process_start_filetime) { return $false }
    return ([IO.Path]::GetFileName($clientProcess.Path) -ieq "node.exe" -and
      [string]$clientProcess.Path -ieq [string]$clientMeta.client_process_executable)
  } catch { return $false }
}

function Wait-PortsFreed {
  foreach ($portParam in @($FrontendPort, $TaskApiPort, $ModelControlPort)) {
    $freed = $false
    for ($i = 0; $i -lt 20; $i++) {
      if (-not (Is-PortInUse $portParam)) { $freed = $true; break }
      Start-Sleep -Milliseconds 250
    }
    if (-not $freed) { Fail-Closed "port ${portParam} did not free after stopping owned children" }
  }
}

# Detect installed CLIs only; authentication/compatibility remain host readiness checks.
$agentCliTools = @(
  @{ Name = "opencode"; Executables = @("opencode"); Label = "OpenCode" }
  @{ Name = "codex"; Executables = @("codex"); Label = "Codex CLI" }
  @{ Name = "claude_code"; Executables = @("claude"); Label = "Claude Code CLI" }
)
$agentCliPaths = [ordered]@{}
foreach ($tool in $agentCliTools) {
  foreach ($executable in $tool.Executables) {
    $cliPath = Find-Executable $executable
    if ($cliPath) {
      $agentCliPaths[$tool.Name] = $cliPath
      break
    }
  }
}
$opencode = $agentCliPaths["opencode"]
if ($agentCliPaths.Count -eq 0) {
  $options = @($agentCliTools | ForEach-Object { "$($_.Label) ($($_.Executables -join ', '))" })
  Fail-Closed "prerequisite missing: install at least one agent CLI: $($options -join ', ')"
}
foreach ($tool in $agentCliPaths.GetEnumerator()) {
  Write-Output "dev-up: found $($tool.Key): $($tool.Value)"
}
# Empty child setting also clears an inherited OpenCode-only model default.
$effectiveOpenCodeModel = if ($opencode) { $OpenCodeModel } else { "" }
$agentCliSignature = $agentCliPaths | ConvertTo-Json -Compress

$stackReused = $false
if (Test-Path -LiteralPath $pidFile) {
  $runtimeState = $null
  $rawRecord = $null
  try { $rawRecord = Get-Content -LiteralPath $pidFile -Raw -Encoding UTF8 -ErrorAction SilentlyContinue } catch { $rawRecord = $null }
  if ([string]::IsNullOrWhiteSpace($rawRecord)) {
    Write-Warning "dev-up: invalid runtime state at ${pidFile} (empty record); starting fresh"
  } else {
    try { $runtimeState = $rawRecord | ConvertFrom-Json -ErrorAction Stop } catch {
      Write-Warning "dev-up: invalid runtime state at ${pidFile} (unparseable record); starting fresh"
    }
  }
  if ($runtimeState -and $runtimeState.children) {
    # A record none of whose children is still provably owned (root gone or its PID reused by
    # another program, e.g. after a reboot, and its named job object gone; a job object lives
    # as long as any process in it) and whose service ports are all free can no longer own a
    # running stack. Set it aside instead of refusing every future start.
    $noneOwned = @($runtimeState.children | Where-Object { Test-RecordedChildOwned $_ }).Count -eq 0
    $portsFree = @(@($FrontendPort, $TaskApiPort, $ModelControlPort) | Where-Object { Is-PortInUse $_ }).Count -eq 0
    if ($noneOwned -and $portsFree) {
      $aside = Join-Path (Split-Path -Parent $pidFile) ("devup_pids.stale-" + (Get-Date -Format "yyyyMMddTHHmmss") + ".json")
      Move-Item -LiteralPath $pidFile -Destination $aside
      Write-Warning "dev-up: set aside a runtime record with no owned processes and free ports: ${aside}"
      $runtimeState = $null
    }
  }
  if ($runtimeState -and $runtimeState.children) {
    foreach ($child in $runtimeState.children) {
      if ($child.wrapped -and (Get-Process -Id $child.pid -ErrorAction SilentlyContinue) -and
          -not (Test-RecordedChildOwned $child)) {
        Fail-Closed "recorded live tree job/keeper ownership unavailable; refusing reuse or repair"
      }
      if ($child.wrapped -and -not (Get-Process -Id $child.pid -ErrorAction SilentlyContinue) -and
          -not (Test-RecordedChildOwned $child) -and
          (-not $child.stop_diagnostics -or -not $child.stop_diagnostics.completed)) {
        Fail-Closed "recorded tree ownership unavailable; root absence does not prove descendants exited"
      }
    }
    $recordedRepoDir = [string]$runtimeState.repo_dir
    if (-not ($recordedRepoDir.TrimEnd('\') -ieq ([string]$repoDir).TrimEnd('\'))) {
      if (@($runtimeState.children | Where-Object { Test-RecordedChildOwned $_ }).Count -gt 0) {
        Write-Warning "dev-up: runtime record at ${pidFile} belongs to a different repo_dir; refusing to reuse or stop its children"
      }
    } else {
      $ownedChildren = @($runtimeState.children | Where-Object { Test-RecordedChildOwned $_ })
      $configMatches = (([string]$runtimeState.source_dir).TrimEnd('\') -ieq ([string]$sourceDir).TrimEnd('\')) -and
        ([string]$runtimeState.open_code_model -eq [string]$effectiveOpenCodeModel) -and
        ([string]$runtimeState.agent_cli_signature -eq $agentCliSignature) -and
        ([bool]$runtimeState.client_ui_enabled -eq (-not [bool]$NoBrowser)) -and
        ([string]$runtimeState.client_transport_revision -eq "1")
      $rootsPresent = @($ownedChildren | Where-Object { Get-Process -Id $_.pid -ErrorAction SilentlyContinue }).Count -eq $ownedChildren.Count
      $failedStop = @($ownedChildren | Where-Object { $_.stop_diagnostics -and -not $_.stop_diagnostics.completed }).Count -gt 0
      if ($ownedChildren.Count -eq @($runtimeState.children).Count -and $ownedChildren.Count -gt 0 -and $rootsPresent -and -not $failedStop -and $configMatches -and (Test-StackHealthy)) {
        # Revalidate kernel ownership after readiness, immediately before reuse.
        foreach ($child in $ownedChildren) {
          if (-not (Test-RecordedChildOwned $child)) { Fail-Closed "recorded job/keeper identity changed before reuse" }
        }
        Assert-HostCheckout $runtimeState
        $stackReused = $true
        $ownedList = ($ownedChildren | ForEach-Object { "$($_.name) (pid $($_.pid))" }) -join ", "
        Write-Output "dev-up: stack already running and healthy; reusing recorded runtime: ${ownedList}"
      } elseif ($ownedChildren.Count -gt 0) {
        Assert-HostCheckout $runtimeState
        if ($OpenOnly) {
          Fail-Closed "desktop open could not reuse the existing runtime. No existing process was stopped by this launch. Only when tasks are known to be idle, stop and restart using the original checkout and options."
        }
        foreach ($child in $ownedChildren) {
          Write-Output "dev-up: repair: stopping recorded child $($child.name) (pid $($child.pid))"
          Stop-VerifiedChild $child
        }
        Wait-PortsFreed
      }
    }
  }
}

if ($stackReused) {
  Write-StackSummary
  exit 0
}

$py = Find-Executable "python"
if (-not $py) { Fail-Closed "prerequisite missing: python (not installed)" }

$node = Find-Executable "node"
if (-not $node) { Fail-Closed "prerequisite missing: node (not installed)" }

$npm = Find-Executable "npm"
if (-not $npm) { Fail-Closed "prerequisite missing: npm (not installed)" }

Write-Output "dev-up: startup repo=${repoDir} source=${sourceDir}"
Write-Output "dev-up: py=$py npm=$npm"

$nodeModules = Join-Path $repoDir "frontend\node_modules"
if (-not (Test-Path -LiteralPath $nodeModules)) {
  Fail-Closed "prerequisite missing: frontend/node_modules (run npm install manually before dev-up)"
}

foreach ($port in @($FrontendPort, $TaskApiPort, $ModelControlPort)) {
  if (Is-PortInUse $port) {
    $portProc = Get-PortProcess $port
    $hint = ""
    if ($portProc) { $hint = " (process ${portProc})" }
    Fail-Closed "port ${port} is already occupied by an unknown process${hint}; refusing to interfere"
  }
}

$modelControlEnv = [ordered]@{
  "REVERSE_AGENT_MODEL_CONTROL_HOST" = "127.0.0.1"
  "REVERSE_AGENT_MODEL_CONTROL_PORT" = [string]$ModelControlPort
  "REVERSE_AGENT_MODEL_CONTROL_ORIGIN" = $FrontendUrl
  "REVERSE_AGENT_MODEL_CONTROL_LIVE" = $(if ($null -ne $env:REVERSE_AGENT_MODEL_CONTROL_LIVE) { $env:REVERSE_AGENT_MODEL_CONTROL_LIVE } else { "1" })
}

$taskApiEnv = [ordered]@{
  "REVERSE_AGENT_TASK_SERVICE_HOST" = "127.0.0.1"
  "REVERSE_AGENT_TASK_SERVICE_PORT" = [string]$TaskApiPort
  "REVERSE_AGENT_TASK_SERVICE_ORIGIN" = $FrontendUrl
  "REVERSE_AGENT_REPO_DIR" = $sourceDir
  "REVERSE_AGENT_OPENCODE_MODEL" = $effectiveOpenCodeModel
}

$frontendEnv = [ordered]@{
  "VITE_TASK_API_BASE" = $TaskApiUrl
  "VITE_MODEL_CONTROL_API_BASE" = "http://127.0.0.1:${ModelControlPort}/api"
  "VITE_PORT" = [string]$FrontendPort
  "VITE_INLINE_CONFIG" = "server.port=${FrontendPort};server.host=127.0.0.1;server.strictPort=true"
}

$clientReopenId = if ($NoBrowser) { "" } else { [guid]::NewGuid().ToString("N") }
$combinedTrustedHostEnv = [ordered]@{
  "REVERSE_AGENT_TRUSTED_CLIENT_REOPEN_ID" = $clientReopenId
  "REVERSE_AGENT_MODEL_CONTROL_HOST" = "127.0.0.1"
  "REVERSE_AGENT_MODEL_CONTROL_PORT" = [string]$ModelControlPort
  "REVERSE_AGENT_MODEL_CONTROL_ORIGIN" = $FrontendUrl
  "REVERSE_AGENT_MODEL_CONTROL_LIVE" = $(if ($null -ne $env:REVERSE_AGENT_MODEL_CONTROL_LIVE) { $env:REVERSE_AGENT_MODEL_CONTROL_LIVE } else { "1" })
  "REVERSE_AGENT_TASK_SERVICE_HOST" = "127.0.0.1"
  "REVERSE_AGENT_TASK_SERVICE_PORT" = [string]$TaskApiPort
  "REVERSE_AGENT_TASK_SERVICE_ORIGIN" = $FrontendUrl
  "REVERSE_AGENT_REPO_DIR" = $sourceDir
  "REVERSE_AGENT_OPENCODE_MODEL" = $effectiveOpenCodeModel
  "REVERSE_AGENT_AUTONOMOUS" = "1"
  "REVERSE_AGENT_TRUSTED_CLIENT_UI" = $(if ($NoBrowser) { "0" } else { "1" })
  "REVERSE_AGENT_TRUSTED_CLIENT_NODE" = $node
  # One-time adoption source for the pre-host-owned checkout TaskStore. The
  # host copies it only while the user-data store is absent and never edits it.
  "REVERSE_AGENT_LEGACY_TASK_DB_PATH" = (Join-Path $runtimeDir "tasks.sqlite3")
  # Native account executors: the host only probes CLI help and login status
  # (no model call); the CLIs keep owning their ChatGPT / Claude logins.
  "REVERSE_AGENT_CODEX_ENABLED" = "1"
  "REVERSE_AGENT_CLAUDE_CODE_ENABLED" = "1"
  # A native crash (access violation) writes every thread's Python stack to this
  # service's log, so a silent exit says whether it crashed or was killed (2026-11-18).
  "PYTHONFAULTHANDLER" = "1"
}

$checkoutBefore = Get-HostCheckout
$combinedProc = Start-ServiceProcess `
  -name "combined-trusted-host" `
  -cmd $py -serviceArgs @("-m", "reverse_agent.platform_v1.trusted_host") `
  -env $combinedTrustedHostEnv -cwd $repoDir -logDir $runtimeDir

# Both services are independent until the trusted client attaches.
# Keep both in the same failure cleanup list and retain all health checks.
$frontendProc = Start-ServiceProcess `
  -name "frontend-vite" `
  -cmd $npm -serviceArgs @("--prefix", "frontend", "run", "dev", "--", "--host", "127.0.0.1", "--port", [string]$FrontendPort, "--strictPort", "--configLoader", "runner") `
  -env $frontendEnv -cwd $repoDir -logDir $runtimeDir

# Poll for early readiness. Retain the full HTTP retry allowance for
# slower machines and fail through the owned cleanup path on process exit.
$bindDeadline = [DateTime]::UtcNow.AddMilliseconds(2000)
try {
  while ([DateTime]::UtcNow -lt $bindDeadline -and !$combinedProc.HasExited -and !$frontendProc.HasExited) {
    if ((Is-PortInUse $ModelControlPort) -and (Is-PortInUse $TaskApiPort)) { break }
    Start-Sleep -Milliseconds 100
  }
} catch { Fail-Closed "Unable to inspect service listeners" }

if (-not $combinedProc.HasExited) {
  $mcHealthy = Wait-ServiceReady -url "$ModelControlUrl/api/model-profiles"
  $taskHealthy = Wait-ServiceReady -url "${TaskApiUrl}/api/health"
  if (-not $mcHealthy) {
    Fail-Closed "Model Control did not become healthy at ${ModelControlUrl}"
  }
  if (-not $taskHealthy) {
    Fail-Closed "Task API did not become healthy at ${TaskApiUrl}"
  }
} else {
  Fail-Closed "Combined trusted host exited before health check"
}

if (-not $frontendProc.HasExited) {
  if (-not (Wait-ServiceReady -url "$FrontendUrl/")) {
    Fail-Closed "Frontend did not become healthy at ${FrontendUrl}"
  }
} else {
  Fail-Closed "Frontend exited before health check"
}

if (-not $NoBrowser) {
  # The host opens the client only after its startup sweep, which can take over a
  # minute when goals need repair or rerouting (2026-11-19: ~70 s; a fixed 30 s wait
  # failed closed and left no host, so the watchdog's restart failed the same way).
  # Wait while the host process lives, up to a bound; stop at once if it exits.
  $clientReady = $false
  $clientDeadline = (Get-Date).AddSeconds($TrustedClientReadySeconds)
  $startupExited = $false
  while ((Get-Date) -lt $clientDeadline) {
    if (Test-TrustedClientReady $clientReopenId ([ref]$startupExited)) { $clientReady = $true; break }
    if ($startupExited) { Fail-Closed "Daily client closed before confirming the running version" }
    if ($combinedProc.HasExited) { Fail-Closed "Combined trusted host exited before the trusted client was ready" }
    Start-Sleep -Milliseconds 250
  }
  if (-not $clientReady) { Fail-Closed "trusted client did not become ready within ${TrustedClientReadySeconds}s" }
}

$urlMap = [ordered]@{
  "combined-trusted-host" = $ModelControlUrl
  "frontend-vite" = $FrontendUrl
}

$persistentChildren = foreach ($child in $script:startedChildren) {
  if (-not (Test-RecordedJobReady $child $child.handle)) { Fail-Closed "new service job/keeper identity unavailable after readiness" }
  [ordered]@{
    name = $child.name
    pid = $child.pid
    expected_exe = $child.expected_exe
    start_time = $child.start_time
    cmd = $child.cmd
    service_args = $child.serviceArgs
    wrapped = $child.wrapped
    job_name = $child.job_name
    keeper_pid = $child.keeper_pid
    keeper_start_time = $child.keeper_start_time
    url = $urlMap[$child.name]
  }
}

# This describes the checkout at startup, not a binary or an execution authority.
$checkoutAfter = Get-HostCheckout
$revision = "UNKNOWN"
$trackedClean = $null
if ($checkoutBefore.head -ne "UNKNOWN" -and $checkoutBefore.head -eq $checkoutAfter.head -and
    $null -ne $checkoutBefore.clean -and $null -ne $checkoutAfter.clean) {
  $trackedClean = $checkoutBefore.clean -and $checkoutAfter.clean
  if ($trackedClean) { $revision = $checkoutBefore.head }
}
if ($revision -eq "UNKNOWN") {
  Write-Warning "dev-up: host checkout revision UNKNOWN at startup."
}
$record = [ordered]@{
  checkout_revision_at_start = $revision
  checkout_tracked_clean_at_start = $trackedClean
  created_at = (Get-Date -Format o)
  repo_dir = $repoDir
  source_dir = $sourceDir
  open_code_model = $effectiveOpenCodeModel
  agent_cli_signature = $agentCliSignature
  client_ui_enabled = (-not [bool]$NoBrowser)
  client_reopen_id = $clientReopenId
  client_metadata_external = -not [string]::IsNullOrWhiteSpace($env:REVERSE_AGENT_TASK_DB_DIR)
  client_transport_revision = "1"
  children = $persistentChildren
  metadata = [ordered]@{
    frontend_url = $FrontendUrl
    task_api_url = $TaskApiUrl
    model_control_url = $ModelControlUrl
    installed_agent_clis = $agentCliPaths
    unattended_coordinator = "enabled"
    open_code_model = $effectiveOpenCodeModel
  }
}

$record | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $pidFile -Encoding UTF8

Write-StackSummary

# The combined host owns the authenticated browser. A generic URL launch has
# no private session capability and is intentionally not used here.
