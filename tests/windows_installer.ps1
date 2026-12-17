#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Setup,
    [Parameter(Mandatory)][string]$Executable
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
if ($env:GITHUB_ACTIONS -ne "true" -or $env:RUNNER_ENVIRONMENT -ne "github-hosted") {
    throw "Installer integration tests may run only on disposable GitHub-hosted Windows runners."
}
if (Get-CimInstance Win32_Service -Filter "Name='AirPrintBridge'") {
    throw "An AirPrintBridge service already exists; refusing to alter it."
}
$directory = Join-Path $env:RUNNER_TEMP ("airprint-installer-" + [guid]::NewGuid())
$uninstaller = Join-Path $directory "unins000.exe"
$configuration = '{"printer_name":"Installer test; service deliberately not started"}'
$log = "Preserve this user-created log."

function Invoke-Installer([string]$Path, [string]$Arguments) {
    $process = Start-Process -FilePath $Path -ArgumentList $Arguments -Wait -PassThru
    if ($process.ExitCode -ne 0) { throw "Installer process failed with exit code $($process.ExitCode)." }
}

try {
    # No firewall changes, discovery, network listener, or printer jobs in this test.
    $arguments = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /TASKS=`"`" /DIR=`"$directory`""
    Invoke-Installer $Setup "$arguments /LOG=`"$env:RUNNER_TEMP\airprint-install.log`""
    Set-Content -LiteralPath (Join-Path $directory "config.json") -Value $configuration -NoNewline
    Set-Content -LiteralPath (Join-Path $directory "airprint_bridge.log") -Value $log -NoNewline
    Invoke-Installer $Setup "$arguments /LOG=`"$env:RUNNER_TEMP\airprint-upgrade.log`""
    $service = Get-CimInstance Win32_Service -Filter "Name='AirPrintBridge'"
    if (-not $service -or $service.State -ne "Stopped" -or $service.StartMode -ne "Auto") {
        throw "The installer did not register the stopped, automatic service correctly."
    }
    $installed = Join-Path $directory "AirPrintBridge.exe"
    if ($service.PathName.Trim('"') -ne $installed) { throw "The service points to the wrong executable." }
    if ((Get-FileHash $installed).Hash -ne (Get-FileHash $Executable).Hash) {
        throw "The installer did not deploy the tested executable."
    }
    if ((Get-Content -Raw (Join-Path $directory "config.json")) -ne $configuration) {
        throw "Upgrade changed the user's configuration."
    }
    Invoke-Installer $uninstaller '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART'
    if (Get-CimInstance Win32_Service -Filter "Name='AirPrintBridge'") {
        throw "Uninstallation left the service registered."
    }
    if (Test-Path -LiteralPath $installed) { throw "Uninstallation left the application executable." }
    if ((Get-Content -Raw (Join-Path $directory "config.json")) -ne $configuration -or
        (Get-Content -Raw (Join-Path $directory "airprint_bridge.log")) -ne $log) {
        throw "Upgrade or uninstallation removed the user's configuration or logs."
    }
}
finally {
    if (Test-Path -LiteralPath $uninstaller) {
        Invoke-Installer $uninstaller '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART'
    }
}
