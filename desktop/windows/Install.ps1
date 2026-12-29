# Per-user install. Never starts the client or changes a display.
[CmdletBinding(SupportsShouldProcess)]
param([switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:LOCALAPPDATA 'Programs\MatrixHub'
$start = Join-Path ([Environment]::GetFolderPath('Programs')) 'Matrix Hub HDMI.lnk'
$registration = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$files = 'MatrixHub.exe','MatrixHub.dll','MatrixHub.Core.dll','MatrixHub.runtimeconfig.json','MatrixHub.deps.json','Display.dll','Presenter.dll'
if (Get-Process -Name MatrixHub -ErrorAction SilentlyContinue) {throw 'Use Stop and exit in the tray first.'}
if ((Test-Path -LiteralPath $root) -and ((Get-Item -LiteralPath $root -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Unexpected link at the installation location.'
}
if ($Uninstall) {
    if (-not $PSCmdlet.ShouldProcess($root, 'Remove the desktop app and local pairing')) {return}
    if (-not (Test-Path -LiteralPath (Join-Path $root 'MatrixHub.runtimeconfig.json'))) {throw 'No installation found.'}
    $auto = Get-ItemPropertyValue -LiteralPath $registration -Name 'MatrixHub.HDMI' -ErrorAction SilentlyContinue
    if ($auto -eq ('"' + (Join-Path $root 'MatrixHub.exe') + '" --background')) {
        Remove-ItemProperty -LiteralPath $registration -Name 'MatrixHub.HDMI'
    }
    $account = Join-Path $env:LOCALAPPDATA 'MatrixHub\Desktop\account.bin'
    foreach ($path in @($start, $account, "$account.new") + @($files | ForEach-Object {Join-Path $root $_})) {
        if (Test-Path -LiteralPath $path -PathType Leaf) {Remove-Item -LiteralPath $path}
    }
    Write-Output 'Revoke this PC in Computers on the hub.'
    return
}
foreach ($file in $files) {
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $file) -PathType Leaf)) {throw 'Use the complete build/package folder.'}
}
function Get-ExecutableMachine([string]$Path) {
    $reader = [IO.BinaryReader]::new([IO.File]::OpenRead($Path))
    try {
        if ($reader.ReadUInt16() -ne 0x5A4D) {throw 'Invalid executable.'}
        $reader.BaseStream.Position = 0x3C
        $reader.BaseStream.Position = $reader.ReadUInt32()
        if ($reader.ReadUInt32() -ne 0x4550) {throw 'Invalid PE header.'}
        return $reader.ReadUInt16()
    } finally { $reader.Dispose() }
}

function Test-MatchingDesktopRuntime([string]$AppHost, [string[]]$Hosts) {
    $machine = Get-ExecutableMachine $AppHost
    foreach ($candidate in $Hosts) {
        if ((Get-ExecutableMachine $candidate) -ne $machine) {continue}
        $runtimes = & $candidate --list-runtimes
        if ($LASTEXITCODE -eq 0 -and ($runtimes -match '^Microsoft.WindowsDesktop.App 10\.0\.\d+ ')) {return $true}
    }
    return $false
}

$hosts = @(Get-Command dotnet.exe -CommandType Application -All -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty Source -Unique)
if (-not (Test-MatchingDesktopRuntime (Join-Path $PSScriptRoot 'MatrixHub.exe') $hosts)) {
    throw 'Install the .NET 10 Desktop Runtime matching the Matrix Hub architecture and make dotnet available on PATH.'
}
if (-not $PSCmdlet.ShouldProcess($root, 'Install Matrix Hub for the current user')) {return}
[void][IO.Directory]::CreateDirectory($root)
foreach ($file in $files) {Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $root -Force}
$link = (New-Object -ComObject WScript.Shell).CreateShortcut($start)
$link.TargetPath = Join-Path $root 'MatrixHub.exe'
$link.WorkingDirectory = $root
$link.Save()
Write-Output 'Installed. Launch Matrix Hub HDMI from Start to pair.'
