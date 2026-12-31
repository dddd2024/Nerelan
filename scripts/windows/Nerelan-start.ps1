# Stable entry installed alongside NerelanDaily.py outside the versioned checkout.
param([switch]$Manage, [switch]$VerifyListeners, [int]$RevealClient = 0)
$ErrorActionPreference = 'Stop'
if ($VerifyListeners) {
    # Reuse dev-down's Windows job-object API, never its stop path.
    $repo = Join-Path (Split-Path -Parent $PSScriptRoot) "Nerelan"
    . (Join-Path $repo "dev-down.ps1") -RepoDir $repo -FunctionsOnly
    Initialize-OwnedJobType
    $record = Get-Content -Raw -Encoding UTF8 -LiteralPath $pidFile | ConvertFrom-Json
    if (@($record.children).Count -ne 2) { throw "Incomplete daily stack" }
    $native = [NerelanOwnedJob].GetMethod("LoopbackPid")
    if (!$native) {
        # Older verified checkouts retain their original listener check.
        $listeners = @(Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 4517,9265,9266 -State Listen -ErrorAction Stop)
        if ($listeners.Count -ne 3) { throw "Incomplete daily stack" }
    }
    foreach ($name in @("combined-trusted-host","frontend-vite")) {
        $children = @($record.children | Where-Object name -eq $name)
        if ($children.Count -ne 1 -or !$children[0].wrapped) { throw "Unknown process record" }
        $child = $children[0]
        $job = [NerelanOwnedJob]::Open($child.job_name)
        if ($job -eq [IntPtr]::Zero) { throw "Missing job" }
        try {
            $ports = if ($name -eq "frontend-vite") { 4517 } else { 9265,9266 }
            foreach ($port in $ports) {
                if ($native) {
                    $ownerId = [NerelanOwnedJob]::LoopbackPid($port)
                } else {
                    $listener = @($listeners | Where-Object LocalPort -eq $port)
                    if ($listener.Count -ne 1) { throw "Unknown listener" }
                    $ownerId = $listener[0].OwningProcess
                }
                if (!$ownerId) { throw "Unknown listener" }
                $owner = Get-Process -Id $ownerId -ErrorAction Stop
                if (-not [NerelanOwnedJob]::Contains($job,$owner)) { throw "Wrong service on daily port" }
            }
        } finally { [NerelanOwnedJob]::Close($job) }
    }
    if ($RevealClient -gt 0) {
        # Only restore a client belonging to the verified host job on this desktop.
        $hostGroup = $record.children | Where-Object name -eq "combined-trusted-host"
        $job = [NerelanOwnedJob]::Open($hostGroup.job_name)
        if ($job -eq [IntPtr]::Zero) { throw "Missing daily job" }
        try {
            $node = Get-Process -Id $RevealClient -ErrorAction Stop
            if ($node.ProcessName -ne "node" -or ![NerelanOwnedJob]::Contains($job, $node)) { throw "Unknown client" }
            $browsers = @(Get-CimInstance Win32_Process -Filter "Name='msedge.exe' AND ParentProcessId=$RevealClient" -Property ProcessId)
            if ($browsers.Count -eq 1) {
                $edge = Get-Process -Id $browsers[0].ProcessId -ErrorAction Stop
                if ([NerelanOwnedJob]::Contains($job, $edge) -and $edge.MainWindowHandle -and
                        $edge.MainWindowTitle -match '^(\u65e5\u5e38\u7248 \u00b7 |Nerelan \u2014 |.+ \u2014 Nerelan - )') {
                    Add-Type -Namespace Nerelan -Name Window -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool IsIconic(System.IntPtr h);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool ShowWindowAsync(System.IntPtr h, int cmd);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool SetForegroundWindow(System.IntPtr h);
'@
                    $handle = $edge.MainWindowHandle
                    if ([Nerelan.Window]::IsIconic($handle)) { [void][Nerelan.Window]::ShowWindowAsync($handle, 9) }
                    [void][Nerelan.Window]::SetForegroundWindow($handle)
                }
            }
        } finally { [NerelanOwnedJob]::Close($job) }
    }
    exit 0
}
try {
    $python = (Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    $options = @('-I', '-B', '-X', 'utf8', (Join-Path $PSScriptRoot 'NerelanDaily.py'))
    if ($Manage) { $options += '--manage' }
    & $python @options
    exit $LASTEXITCODE
} catch {
    Add-Type -AssemblyName System.Windows.Forms
    [Windows.Forms.MessageBox]::Show('Could not start the Nerelan daily launcher. Check Python and the installed files.', 'Nerelan', 'OK', 'Error') | Out-Null
    exit 1
}
