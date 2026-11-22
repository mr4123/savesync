<#
.SYNOPSIS
  One-time setup so SaveSync can switch your EXISTING WireGuard tunnel on and off around syncs.

.DESCRIPTION
  Uses a tunnel you've already imported into the official WireGuard for Windows app.
  Nothing is copied, created or changed in your tunnel configuration.

  WireGuard runs each tunnel as a Windows service, and starting/stopping a service
  needs administrator rights. So this script (run once, as administrator) registers
  two scheduled tasks for your user:

    "SaveSync VPN Up"    -> wireguard.exe /installtunnelservice "<WireGuard's own stored config for the tunnel>"
    "SaveSync VPN Down"  -> wireguard.exe /uninstalltunnelservice <tunnel name>

  That is exactly what the WireGuard app does when you click Activate / Deactivate.
  SaveSync triggers the tasks without a UAC prompt; they can only start or stop this one tunnel.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File vpn-setup.ps1              # lists your tunnels and asks which one
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File vpn-setup.ps1 -Tunnel home
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File vpn-setup.ps1 -Remove
#>
#Requires -RunAsAdministrator
[CmdletBinding(DefaultParameterSetName = "Install")]
param(
    [Parameter(ParameterSetName = "Install")]
    [string]$Tunnel,

    # The Windows account that runs SaveSync. Defaults to whoever is signed in at the console,
    # which is right even when you elevate with a different admin account.
    [Parameter(ParameterSetName = "Install")]
    [string]$User,

    [Parameter(ParameterSetName = "Remove", Mandatory = $true)]
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$TaskUp = "SaveSync VPN Up"
$TaskDown = "SaveSync VPN Down"

if ($Remove) {
    foreach ($t in @($TaskUp, $TaskDown)) {
        if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $t -Confirm:$false
            Write-Host "Removed scheduled task: $t"
        }
    }
    Write-Host "SaveSync can no longer switch WireGuard. Your WireGuard app and tunnels are untouched."
    exit 0
}

$WireGuard = Join-Path $env:ProgramFiles "WireGuard\wireguard.exe"
$ConfigDir = Join-Path $env:ProgramFiles "WireGuard\Data\Configurations"
if (-not (Test-Path $WireGuard)) {
    throw "WireGuard for Windows isn't installed (expected $WireGuard)."
}

# Tunnels imported into the WireGuard app (it stores them encrypted as <name>.conf.dpapi).
$stored = @(Get-ChildItem -Path $ConfigDir -File -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like "*.conf.dpapi" -or $_.Name -like "*.conf" })
$names = @($stored | ForEach-Object { $_.Name -replace '\.conf(\.dpapi)?$', '' } | Sort-Object -Unique)
if ($names.Count -eq 0) {
    throw "No tunnels found in the WireGuard app ($ConfigDir). Import your tunnel into WireGuard first."
}

if (-not $Tunnel) {
    Write-Host "Tunnels in your WireGuard app:"
    for ($i = 0; $i -lt $names.Count; $i++) { Write-Host ("  {0}. {1}" -f ($i + 1), $names[$i]) }
    if ($names.Count -eq 1) {
        $Tunnel = $names[0]
        Write-Host "Using the only tunnel: $Tunnel"
    } else {
        $pick = Read-Host "Which one should SaveSync use? (number)"
        $n = 0
        if (-not [int]::TryParse($pick, [ref]$n) -or $n -lt 1 -or $n -gt $names.Count) { throw "No tunnel chosen." }
        $Tunnel = $names[$n - 1]
    }
}
if ($names -notcontains $Tunnel) {
    throw "The WireGuard app has no tunnel named '$Tunnel'. Tunnels found: $($names -join ', ')"
}
# Prefer the app's encrypted copy; a plain .conf only exists briefly before WireGuard encrypts it.
$config = Join-Path $ConfigDir "$Tunnel.conf.dpapi"
if (-not (Test-Path $config)) { $config = Join-Path $ConfigDir "$Tunnel.conf" }

if (-not $User) {
    $User = (Get-CimInstance Win32_ComputerSystem).UserName
    if (-not $User) { $User = "$env:USERDOMAIN\$env:USERNAME" }
}

Get-ScheduledTask -TaskName $TaskUp, $TaskDown -ErrorAction SilentlyContinue |
    Unregister-ScheduledTask -Confirm:$false
$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew
$up = New-ScheduledTaskAction -Execute $WireGuard -Argument "/installtunnelservice `"$config`""
$down = New-ScheduledTaskAction -Execute $WireGuard -Argument "/uninstalltunnelservice $Tunnel"
Register-ScheduledTask -TaskName $TaskUp -Action $up -Principal $principal -Settings $settings `
    -Description "Activates the '$Tunnel' WireGuard tunnel for SaveSync" | Out-Null
Register-ScheduledTask -TaskName $TaskDown -Action $down -Principal $principal -Settings $settings `
    -Description "Deactivates the '$Tunnel' WireGuard tunnel for SaveSync" | Out-Null

Write-Host ""
Write-Host "Done. SaveSync will activate/deactivate your WireGuard tunnel:" -NoNewline
Write-Host " $Tunnel" -ForegroundColor Green
Write-Host "In SaveSync: Settings -> WireGuard, tick 'Connect WireGuard for syncs', press Detect (or type '$Tunnel'), then Test."
