# Per-user install. Never starts the client or changes a display.
[CmdletBinding(SupportsShouldProcess)]
param([switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:LOCALAPPDATA 'Programs\MatrixHub'
$start = Join-Path ([Environment]::GetFolderPath('Programs')) 'Matrix Hub HDMI.lnk'
$registration = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$files = 'MatrixHub.exe','MatrixHub.dll','MatrixHub.runtimeconfig.json','MatrixHub.deps.json','Display.dll','Presenter.dll'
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
if (-not (dotnet --list-runtimes | Select-String '^Microsoft.WindowsDesktop.App 10\.')) {throw 'Install the .NET 10 Desktop Runtime first.'}
if (-not $PSCmdlet.ShouldProcess($root, 'Install Matrix Hub for the current user')) {return}
[void][IO.Directory]::CreateDirectory($root)
foreach ($file in $files) {Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $root -Force}
$link = (New-Object -ComObject WScript.Shell).CreateShortcut($start)
$link.TargetPath = Join-Path $root 'MatrixHub.exe'
$link.WorkingDirectory = $root
$link.Save()
Write-Output 'Installed. Launch Matrix Hub HDMI from Start to pair.'
