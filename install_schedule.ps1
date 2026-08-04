<#
.SYNOPSIS
    Registers (or removes) the Windows Scheduled Task that runs the Weibo ->
    Feishu stock digest every day at 12:00 local time.

.EXAMPLE
    # install with the default 12:00 trigger
    powershell -NoProfile -ExecutionPolicy Bypass -File .\install_schedule.ps1

    # different time
    powershell -NoProfile -ExecutionPolicy Bypass -File .\install_schedule.ps1 -Time 12:30

    # remove
    powershell -NoProfile -ExecutionPolicy Bypass -File .\install_schedule.ps1 -Uninstall

.NOTES
    Run this from a normal (non-elevated) PowerShell. By default the task is
    registered with an S4U principal so it fires at 12:00 even when you are
    signed out (the PC still has to be powered on and awake). Pass
    -OnlyWhenLoggedOn to fall back to an interactive principal.
#>
[CmdletBinding()]
param(
    [string]$TaskName = 'WeiboStockDigest',
    [string]$Time = '12:00',
    [switch]$OnlyWhenLoggedOn,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'

$root = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Definition }
$runner = Join-Path $root 'run_daily.ps1'

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'." -ForegroundColor Yellow
    } else {
        Write-Host "Scheduled task '$TaskName' does not exist." -ForegroundColor Yellow
    }
    return
}

if (-not (Test-Path -LiteralPath $runner)) {
    throw "run_daily.ps1 not found next to this script ($runner)."
}

try {
    $triggerAt = [datetime]::ParseExact($Time, 'HH:mm', [System.Globalization.CultureInfo]::InvariantCulture)
} catch {
    throw "Invalid -Time value '$Time'. Use 24h HH:mm, e.g. 12:00."
}

$action = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument ('-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}"' -f $runner) `
    -WorkingDirectory $root

$trigger = New-ScheduledTaskTrigger -Daily -At $triggerAt

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

$description = 'Fetch the last 24h of @wu2198 Weibo posts, summarize the stock content and push it to Feishu.'
$me = "$env:USERDOMAIN\$env:USERNAME"

function Register-Digest {
    param([Microsoft.Management.Infrastructure.CimInstance]$Principal)
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Principal $Principal `
        -Description $description `
        -Force | Out-Null
}

$interactive = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
$mode = 'only while you are logged on'

if ($OnlyWhenLoggedOn) {
    Register-Digest -Principal $interactive
} else {
    # S4U runs the task without storing a password and works while signed out.
    $s4u = New-ScheduledTaskPrincipal -UserId $me -LogonType S4U -RunLevel Limited
    try {
        Register-Digest -Principal $s4u
        $mode = 'whether you are logged on or not'
    } catch {
        Write-Host "S4U registration failed ($($_.Exception.Message.Trim())); falling back to an interactive task." -ForegroundColor Yellow
        Register-Digest -Principal $interactive
    }
}

Write-Host "Registered scheduled task '$TaskName' - runs daily at $Time, $mode." -ForegroundColor Green
Write-Host ""
Write-Host "Useful commands:"
Write-Host "  Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo"
Write-Host "  Start-ScheduledTask -TaskName $TaskName          # run it right now"
Write-Host "  .\install_schedule.ps1 -Uninstall                # remove it"
