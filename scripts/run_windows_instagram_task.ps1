# Runs with the existing Windows user's GitHub CLI authorization.
param(
    [Parameter(Mandatory)][string]$PythonExe,
    [Parameter(Mandatory)][string]$StateDir,
    [switch]$DryRun
)
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
New-Item -Path $StateDir -ItemType Directory -Force | Out-Null
$log = Join-Path $StateDir "scheduler.log"
function Write-TaskLog([string]$Message) {
    Add-Content -LiteralPath $log -Encoding UTF8 -Value "$([DateTimeOffset]::Now.ToString('o')) $Message"
}

# Interactive installs can register before Explorer refreshes its PATH.
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
    [Environment]::GetEnvironmentVariable("Path", "User") + ";" + $env:Path
$env:PYTHONIOENCODING = "utf-8"
$runner = Join-Path $PSScriptRoot "local_instagram_bridge.py"
Write-TaskLog "start; python=$PythonExe; state=$StateDir; runner=$runner"
try {
    $argsForRunner = @($runner, "--repo-dir", $repo, "--state-dir", $StateDir)
    if (!$DryRun) { $argsForRunner += "--submit-pr" }
    # Start-Process keeps the Console hidden and preserves both streams without
    # Windows PowerShell turning native stderr into a terminating error.
    $quoted = ($argsForRunner | ForEach-Object { '"' + $_ + '"' }) -join " "
    $process = Start-Process -FilePath $PythonExe -ArgumentList $quoted -WindowStyle Hidden -Wait -PassThru
    Write-TaskLog "exit=$($process.ExitCode); see scan_runs.jsonl"
    exit $process.ExitCode
} catch {
    Write-TaskLog "launch failed: $($_.Exception.Message)"
    exit 1
}
