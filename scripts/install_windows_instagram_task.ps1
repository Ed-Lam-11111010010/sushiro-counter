# One-time, opt-in Windows Task Scheduler installer. Run only on user's computer.
[CmdletBinding()]
param(
    [string]$Time = "09:00", # WINDOWS LOCAL TIME, not necessarily Hong Kong time
    [ValidateRange(1,24)][int]$IntervalHours = 3,
    [string]$PythonExe = "",
    [string]$TaskName = "SushiroInstagramReviewCandidates"
)

$ErrorActionPreference = "Stop"
if ($Time -notmatch '^(?:[01]\d|2[0-3]):[0-5]\d$') {
    throw "Time must be local Windows HH:mm format (e.g. 09:00)."
}
if ((24 % $IntervalHours) -ne 0) {
    throw "IntervalHours must divide 24 evenly (e.g. 3, 4, 6, 8, 12, or 24)."
}
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$source = Join-Path $PSScriptRoot "local_instagram_bridge.py"
$launcher = Join-Path $PSScriptRoot "run_windows_instagram_task.ps1"
if (-not (Test-Path -LiteralPath $source)) {
    throw "Missing local_instagram_bridge.py beside this installer."
}
if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    $PythonExe = (Get-Command python.exe -ErrorAction Stop).Source
}
if (-not (Test-Path -LiteralPath $PythonExe)) {
    throw "Python executable not found: $PythonExe"
}
foreach ($program in @("git.exe", "gh.exe")) {
    if (-not (Get-Command $program -ErrorAction SilentlyContinue)) {
        throw "$program is required on PATH before installing the task."
    }
}
& $PythonExe --version
if ($LASTEXITCODE -ne 0) { throw "Python failed its version check." }
& gh auth status *> $null
if ($LASTEXITCODE -ne 0) {
    throw "GitHub CLI is not authenticated. Run gh auth login, then gh auth setup-git."
}

$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existingTask -and $existingTask.State -eq "Running") {
    throw "The scan is running; stop it or let it finish before updating the runner."
}

# Store Python virtualizes AppData writes. Keep state in the existing repo's ignored cache.
$state = Join-Path $repo ".cache\windows-instagram"
New-Item -ItemType Directory -Force -Path $state | Out-Null
$arguments = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "' +
    $launcher + '" -PythonExe "' + $PythonExe + '" -StateDir "' + $state + '"'
$windowsPowerShell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$action = New-ScheduledTaskAction -Execute $windowsPowerShell -Argument $arguments -WorkingDirectory $repo
$startTime = [datetime]::ParseExact($Time, "HH:mm", [Globalization.CultureInfo]::InvariantCulture)
$localTimes = @()
$triggers = for ($hour = 0; $hour -lt 24; $hour += $IntervalHours) {
    $scheduledTime = $startTime.AddHours($hour)
    $localTimes += $scheduledTime.ToString("HH:mm", [Globalization.CultureInfo]::InvariantCulture)
    New-ScheduledTaskTrigger -Daily -At $scheduledTime
}
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20)
# Use only the logged-in user's gh credentials. No stored password/token.
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Principal $principal -Settings $settings -Description "Public Sushiro Instagram scan to draft review PR (no menu publishing)" -Force | Out-Null

Write-Output "Created/updated Windows task: $TaskName"
Write-Output "Windows local scan times: $($localTimes -join ', ') (computer must be awake and user logged in)"
Write-Output "Repeat interval: every $IntervalHours hours; overlapping instances are ignored."
Write-Output "Runner: $source"
Write-Output "Reports: $state"
Write-Output ('Dry-run runner: "' + $source + '"')
Write-Output "To check task: Get-ScheduledTask -TaskName $TaskName"
Write-Output ('To remove task: Unregister-ScheduledTask -TaskName ' + $TaskName + ' -Confirm:$false')
