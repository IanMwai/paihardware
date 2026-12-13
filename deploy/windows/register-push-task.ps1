<#
.SYNOPSIS
  Archive this clone's finished runs automatically: a scheduled task that runs
  `pai archive push-ready` every 30 minutes as you.

.DESCRIPTION
  Run once per lab member, in that person's own PowerShell (not as admin),
  from their clone:

      powershell -ExecutionPolicy Bypass -File deploy\windows\register-push-task.ps1

  The task runs under your Windows account because the Globus login and the
  FASRC session live in your profile. It pushes runs that are ready (and
  errored runs with a useful amount of data, as partial runs), refreshes
  pending transfers, and records the outcome so `pai runs list` and
  `pai status` show a failing sweep with the fix. Output is appended to
  output\.push-ready.log.

  -WhenLoggedOff also runs it while you are signed out (S4U logon: no stored
  password; Globus over HTTPS still works, network shares would not).

  The first person to run it as administrator (-SetupStateFolder) also creates
  C:\ProgramData\pai, the machine-wide folder where `pai hardware` records the
  active run so other users' runs refuse to start over it. Every user needs to
  be able to write there.

.EXAMPLE
  register-push-task.ps1 -IntervalMinutes 15
  register-push-task.ps1 -Remove
#>
param(
    [int]$IntervalMinutes = 30,
    [switch]$WhenLoggedOff,
    [switch]$SetupStateFolder,
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$taskName = "PAI archive push-ready ($env:USERNAME)"

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if ($SetupStateFolder) {
    if (-not (Test-Admin)) { throw '-SetupStateFolder needs an administrator PowerShell.' }
    $state = Join-Path $env:ProgramData 'pai'
    New-Item -ItemType Directory -Force -Path $state | Out-Null
    # Users: modify, inherited by files created later (active_run.json, ...).
    icacls $state /grant '*S-1-5-32-545:(OI)(CI)M' | Out-Null
    Write-Host "State folder ready: $state (all users can write)."
    if (-not $PSBoundParameters.ContainsKey('IntervalMinutes') -and -not $Remove) { return }
}

if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task '$taskName'."
    return
}

$pai = Join-Path $repo '.venv\Scripts\pai.exe'
if (-not (Test-Path $pai)) { throw "pai not found at $pai - create the venv and pip install -e . first." }
$log = Join-Path $repo 'output\.push-ready.log'
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null

$action = New-ScheduledTaskAction -Execute 'cmd.exe' -WorkingDirectory $repo `
    -Argument "/c `"`"$pai`" archive push-ready >> `"$log`" 2>&1`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
$logon = if ($WhenLoggedOff) { 'S4U' } else { 'Interactive' }
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType $logon -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description "pai archive push-ready for $repo" -Force | Out-Null

Write-Host "Scheduled '$taskName': every $IntervalMinutes min ($logon logon)."
Write-Host "Log: $log"
Write-Host "Run it now with: Start-ScheduledTask -TaskName '$taskName'"
if (-not (Test-Path (Join-Path $env:ProgramData 'pai'))) {
    Write-Host "Note: C:\ProgramData\pai does not exist yet. Ask an admin to run this script once with -SetupStateFolder,"
    Write-Host "      so every user's pai hardware can see the others' active runs."
}
