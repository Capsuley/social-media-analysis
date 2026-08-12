<#
.SYNOPSIS
    Runs the Weibo -> Feishu stock digest once. Intended to be launched by
    Windows Task Scheduler every day at 09:00.

.DESCRIPTION
    Resolves a Python interpreter, runs weibo_feishu_digest.py from this folder
    and writes a rotating-ish daily log under .\logs\.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\run_daily.ps1
    powershell -NoProfile -ExecutionPolicy Bypass -File .\run_daily.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [double]$Hours = 24,
    [switch]$Verbose_
)

$ErrorActionPreference = 'Stop'

$root = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Definition }
Set-Location -LiteralPath $root

$logDir = Join-Path $root 'logs'
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$logFile = Join-Path $logDir ("digest-{0}.log" -f (Get-Date -Format 'yyyy-MM-dd'))

function Import-PersistentEnvironmentVariable {
    param([Parameter(Mandatory = $true)][string]$Name)

    foreach ($target in @(
        [System.EnvironmentVariableTarget]::User,
        [System.EnvironmentVariableTarget]::Machine
    )) {
        $value = [System.Environment]::GetEnvironmentVariable($Name, $target)
        if (-not [string]::IsNullOrWhiteSpace($value)) {
            [System.Environment]::SetEnvironmentVariable(
                $Name,
                $value,
                [System.EnvironmentVariableTarget]::Process
            )
            Write-Host ("[{0}] loaded {1} from the persistent {2} environment" -f
                (Get-Date -Format 's'), $Name, $target)
            return
        }
    }
}

function Resolve-LookbackHours {
    param(
        [Parameter(Mandatory = $true)][double]$MinimumHours,
        [Parameter(Mandatory = $true)][string]$StatePath
    )

    if (-not (Test-Path -LiteralPath $StatePath)) {
        return $MinimumHours
    }

    try {
        $state = Get-Content -LiteralPath $StatePath -Raw -Encoding utf8 | ConvertFrom-Json
    } catch {
        Write-Warning ("Could not read catch-up state from {0}: {1}" -f $StatePath, $_.Exception.Message)
        return $MinimumHours
    }

    $lastRunText = [string]$state.last_run
    if ([string]::IsNullOrWhiteSpace($lastRunText)) {
        return $MinimumHours
    }

    $lastRun = [datetimeoffset]::MinValue
    $parsed = [datetimeoffset]::TryParse(
        $lastRunText,
        [System.Globalization.CultureInfo]::InvariantCulture,
        [System.Globalization.DateTimeStyles]::RoundtripKind,
        [ref]$lastRun
    )
    if (-not $parsed) {
        Write-Warning ("Ignoring invalid last_run value in {0}" -f $StatePath)
        return $MinimumHours
    }

    # Include a small overlap because last_run is recorded after delivery.
    $catchUpHours = ([datetimeoffset]::Now - $lastRun).TotalHours + (5.0 / 60.0)
    if ($catchUpHours -le $MinimumHours) {
        return $MinimumHours
    }

    $effectiveHours = [Math]::Ceiling($catchUpHours * 10.0) / 10.0
    Write-Host ("[{0}] catch-up enabled: expanding lookback from {1:g} to {2:g} hours" -f
        (Get-Date -Format 's'), $MinimumHours, $effectiveHours)
    return $effectiveHours
}

function Resolve-Python {
    foreach ($candidate in @('python', 'python3')) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($cmd) { return @{ Exe = $cmd.Source; Prefix = @() } }
    }
    $py = Get-Command 'py' -ErrorAction SilentlyContinue
    if ($py) { return @{ Exe = $py.Source; Prefix = @('-3') } }
    throw 'Python 3 was not found on PATH. Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".'
}

$persistentCookie = 'WEIBO_COOKIE'
Import-PersistentEnvironmentVariable -Name $persistentCookie

$python = Resolve-Python
$effectiveHours = Resolve-LookbackHours `
    -MinimumHours $Hours `
    -StatePath (Join-Path $root 'state.json')

$cliArgs = @()
$cliArgs += $python.Prefix
$cliArgs += (Join-Path $root 'weibo_feishu_digest.py')
$cliArgs += @('--hours', $effectiveHours.ToString([System.Globalization.CultureInfo]::InvariantCulture))
$cliArgs += @('--log-file', $logFile)
if ($DryRun)   { $cliArgs += '--dry-run' }
if ($Verbose_) { $cliArgs += '--verbose' }

# Make sure Python emits UTF-8 so Chinese text survives redirection.
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

Write-Host ("[{0}] running: {1} {2}" -f (Get-Date -Format 's'), $python.Exe, ($cliArgs -join ' '))
& $python.Exe @cliArgs
$exitCode = $LASTEXITCODE

Add-Content -LiteralPath $logFile -Encoding utf8 -Value ("[{0}] exit code {1}" -f (Get-Date -Format 's'), $exitCode)

if ($exitCode -ne 0) {
    Write-Error ("weibo_feishu_digest.py exited with code {0}. See {1}" -f $exitCode, $logFile)
}
exit $exitCode
