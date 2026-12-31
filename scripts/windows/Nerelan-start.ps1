# Stable entry installed alongside NerelanDaily.py outside the versioned checkout.
param([switch]$Manage, [switch]$VerifyListeners)
$ErrorActionPreference = 'Stop'
if ($VerifyListeners) {
    # Reuse dev-down's Windows job-object API, never its stop path.
    $repo = Join-Path (Split-Path -Parent $PSScriptRoot) "Nerelan"
    . (Join-Path $repo "dev-down.ps1") -RepoDir $repo -FunctionsOnly
    Initialize-OwnedJobType
    $record = Get-Content -Raw -Encoding UTF8 -LiteralPath $pidFile | ConvertFrom-Json
    $listeners = @(Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 4517,9265,9266 -State Listen -ErrorAction Stop)
    if ($listeners.Count -ne 3 -or @($record.children).Count -ne 2) { throw "Incomplete daily stack" }
    foreach ($name in @("combined-trusted-host","frontend-vite")) {
        $children = @($record.children | Where-Object name -eq $name)
        if ($children.Count -ne 1 -or !$children[0].wrapped) { throw "Unknown process record" }
        $child = $children[0]
        $job = [NerelanOwnedJob]::Open($child.job_name)
        if ($job -eq [IntPtr]::Zero) { throw "Missing job" }
        try {
            $ports = if ($name -eq "frontend-vite") { 4517 } else { 9265,9266 }
            foreach ($port in $ports) {
                $listener = @($listeners | Where-Object LocalPort -eq $port)
                if ($listener.Count -ne 1) { throw "Unknown listener" }
                $owner = Get-Process -Id $listener[0].OwningProcess -ErrorAction Stop
                if (-not [NerelanOwnedJob]::Contains($job,$owner)) { throw "Wrong service on daily port" }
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
