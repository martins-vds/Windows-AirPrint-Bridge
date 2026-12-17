[CmdletBinding()]
param(
    [ValidateSet("arm64", "amd64")]
    [string]$Architecture = $(if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -eq "Arm64") { "arm64" } else { "amd64" }),
    [string]$Python = "3.13",
    [switch]$Installer,
    [string]$Iscc
)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $false
Set-StrictMode -Version Latest
if ($env:OS -ne "Windows_NT") { throw "Windows is required to build the service." }
$uv = (Get-Command uv -ErrorAction Stop).Source
$previousEnvironment = $env:UV_PROJECT_ENVIRONMENT
Push-Location $PSScriptRoot
try {
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $PSScriptRoot ".venv-build-$Architecture"
    & $uv sync --locked --no-default-groups --group build --python $Python
    if ($LASTEXITCODE -ne 0) { throw "uv could not synchronize the locked build environment." }
    $pythonExe = Join-Path $env:UV_PROJECT_ENVIRONMENT "Scripts\python.exe"
    $metadata = & $pythonExe -c "import json,sysconfig,tomllib; from pathlib import Path; from airprint.settings import VERSION; p=tomllib.loads(Path('pyproject.toml').read_text(encoding='utf-8')); print(json.dumps(dict(version=p['project']['version'],runtime_version=VERSION,platform=sysconfig.get_platform())))"
    if ($LASTEXITCODE -ne 0) { throw "Could not read build metadata." }
    $metadata = $metadata | ConvertFrom-Json
    $expectedPlatform = if ($Architecture -eq "arm64") { "win-arm64" } else { "win-amd64" }
    if ($metadata.platform -ne $expectedPlatform) {
        throw "Expected $expectedPlatform Python, got $($metadata.platform). Select a matching interpreter with -Python."
    }
    $version = $metadata.version
    if ($version -notmatch '^\d+\.\d+\.\d+$' -or $version -ne $metadata.runtime_version) {
        throw "pyproject.toml and airprint.settings.VERSION must contain the same numeric X.Y.Z version."
    }
    $release = Join-Path $PSScriptRoot "Release"
    New-Item -ItemType Directory -Force $release | Out-Null
    $standalone = Join-Path $release "AirPrintBridge_v${version}_${Architecture}.exe"
    $setup = Join-Path $release "AirPrintBridge_Setup_v${version}_${Architecture}.exe"
    foreach ($path in @($standalone, $setup)) {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path }
    }
    & $pythonExe -m PyInstaller --clean --noconfirm --distpath "dist\$Architecture" --workpath "build\$Architecture" AirPrintBridge.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed for $Architecture." }
    $executable = Join-Path $PSScriptRoot "dist\$Architecture\AirPrintBridge.exe"
    $reader = [System.IO.BinaryReader]::new([System.IO.File]::OpenRead($executable))
    try {
        if ($reader.ReadUInt16() -ne 0x5A4D) { throw "Missing executable DOS header." }
        $reader.BaseStream.Position = 0x3C
        $offset = $reader.ReadInt32()
        $reader.BaseStream.Position = $offset
        if ($reader.ReadUInt32() -ne 0x4550) { throw "Missing executable PE header." }
        $machine = $reader.ReadUInt16()
        $expectedMachine = if ($Architecture -eq "arm64") { 0xAA64 } else { 0x8664 }
        if ($machine -ne $expectedMachine) { throw "The generated executable is not $Architecture." }
    }
    finally { $reader.Dispose() }
    # pywin32's help exits 1; it loads the bundled native imports without starting the service.
    $help = & $executable --help 2>&1 | Out-String
    if ($LASTEXITCODE -ne 1 -or $help -notmatch "Usage:") { throw "Executable smoke test failed: $help" }
    Copy-Item -LiteralPath $executable -Destination $standalone
    if ($Installer) {
        if (-not $Iscc) {
            $command = Get-Command ISCC.exe -ErrorAction SilentlyContinue
            if ($command) { $Iscc = $command.Source }
            else { $Iscc = Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe" }
        }
        if (-not (Test-Path -LiteralPath $Iscc)) { throw "Install Inno Setup 6.4+ or supply -Iscc." }
        & $Iscc "/DMyAppVersion=$version" "/DMyAppArchitecture=$Architecture" "/DSourceExe=$executable" installer.iss
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $setup)) { throw "Inno Setup compilation failed." }
        Write-Host "Installer: $setup"
    }
    Write-Host "Executable: $standalone"
}
finally {
    $env:UV_PROJECT_ENVIRONMENT = $previousEnvironment
    Pop-Location
}
