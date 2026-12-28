#requires -Version 7.0
# Matching OS builds only. No installer, signing, startup entries or application launch.
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('win-x64','win-arm64','linux-x64','linux-arm64','osx-arm64','osx-x64')]
    [string]$Rid,
    [Parameter(Mandatory)]
    [ValidatePattern('\A[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9]+(?:[.-][a-zA-Z0-9]+)*)?\z')]
    [string]$Version,
    [switch]$AppImage
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$Rid = $Rid.ToLowerInvariant()
$desktop = Split-Path -Parent $PSScriptRoot
$repo = Split-Path -Parent $desktop
$output = Join-Path $desktop 'build'
$icon = Join-Path $desktop 'windows/Client/MatrixHub.ico'
$extension = if ($IsWindows) { 'zip' } elseif ($IsMacOS) { 'dmg' } else { 'deb' }
$platform = if ($IsWindows) { 'win' } elseif ($IsMacOS) { 'osx' } else { 'linux' }
if ($Rid.Split('-')[0] -ne $platform) { throw "Build $Rid on a matching OS." }

function Invoke-PackageTool([string]$Tool, [string[]]$Arguments) {
    & $Tool @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Tool failed with exit code $LASTEXITCODE." }
}

function Write-PackageText([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, $Text.Replace("`r", '').TrimEnd() + [char]10)
}

function Export-IconSize([int]$Size, [string]$Path) {
    # The repository's ICO stores individual PNGs. A zero ICO width encodes 256.
    $data = [IO.File]::ReadAllBytes($icon)
    $count = [BitConverter]::ToUInt16($data, 4)
    for ($i = 0; $i -lt $count; $i++) {
        $entry = 6 + 16 * $i
        if ($data[$entry] -ne ($Size % 256)) { continue }
        $length = [BitConverter]::ToUInt32($data, $entry + 8)
        $start = [BitConverter]::ToUInt32($data, $entry + 12)
        if ($start + $length -gt $data.Length -or
            [BitConverter]::ToString($data, $start, 8) -ne '89-50-4E-47-0D-0A-1A-0A') { break }
        [IO.File]::WriteAllBytes($Path, $data[$start..($start + $length - 1)])
        return
    }
    throw "Missing $Size px PNG in MatrixHub.ico"
}

function Assert-AppHost([string]$Path) {
    # Verify the native program itself without executing a foreign architecture.
    $arm = $Rid.EndsWith('-arm64')
    if ($IsMacOS) {
        $arch = if ($arm) { 'arm64' } else { 'x86_64' }
        Invoke-PackageTool lipo @($Path, '-verify_arch', $arch)
        return
    }
    $reader = [IO.BinaryReader]::new([IO.File]::OpenRead($Path))
    try {
        if ($IsWindows) {
            $machine = if ($arm) { 0xaa64 } else { 0x8664 }
            $reader.BaseStream.Position = 0x3c
            $reader.BaseStream.Position = $reader.ReadUInt32()
            if ($reader.ReadUInt32() -ne 0x4550) { throw "Missing PE signature in $Path" }
        } else {
            $machine = if ($arm) { 183 } else { 62 }
            if ($reader.ReadUInt32() -ne 0x464c457f) { throw "Missing ELF signature in $Path" }
            $reader.BaseStream.Position = 18
        }
        if ($reader.ReadUInt16() -ne $machine) { throw "Wrong app host architecture for $Rid." }
    } finally { $reader.Dispose() }
}

function Publish-DesktopProject([string]$Project, [string]$Destination, [string]$Name) {
    Invoke-PackageTool dotnet @('publish', $Project, '-c', 'Release', '-r', $Rid, '--self-contained', 'true',
        '-o', $Destination, "-p:Version=$Version", '-p:PublishSingleFile=false', '-p:DebugType=None', '-p:DebugSymbols=false',
        '-p:NuGetLockFilePath=obj/packaging.lock.json')
    $program = if ($IsWindows) { "$Name.exe" } else { $Name }
    $runtime = if ($IsWindows) { 'coreclr.dll' } elseif ($IsMacOS) { 'libcoreclr.dylib' } else { 'libcoreclr.so' }
    foreach ($file in $program, $runtime, "$Name.dll", "$Name.deps.json", "$Name.runtimeconfig.json") {
        if (!(Test-Path -LiteralPath "$Destination/$file" -PathType Leaf)) { throw "Missing $file for $Rid" }
    }
    Assert-AppHost "$Destination/$program"
    if (!$IsWindows) { Invoke-PackageTool chmod @('0755', "$Destination/$program") }
}

function Get-DependencyRecords([string]$Directory, [string]$Name, [string]$ProjectFolder) {
    $deps = Get-Content -Raw -LiteralPath "$Directory/$Name.deps.json" | ConvertFrom-Json -AsHashtable
    if (!$deps.runtimeTarget.name.EndsWith("/$Rid")) { throw "Wrong runtime for $Name" }
    $assets = Get-Content -Raw -LiteralPath "$ProjectFolder/obj/project.assets.json" | ConvertFrom-Json -AsHashtable
    foreach ($library in ($deps.libraries.Keys | Sort-Object)) {
        $id, $release = $library.Split('/')
        $type = $deps.libraries[$library].type
        $license = switch ($type) {
            'project' { 'MPL-2.0' }
            'runtimepack' { 'MIT (.NET runtime pack, see upstream notices)' }
            default { 'Unknown - review required' }
        }
        $relative = $library.ToLowerInvariant()
        if ($type -eq 'package') {
            foreach ($folder in $assets.packageFolders.Keys) {
                $spec = Join-Path $folder "$relative/$($id.ToLowerInvariant()).nuspec"
                if (!(Test-Path -LiteralPath $spec -PathType Leaf)) { continue }
                [xml]$xml = Get-Content -LiteralPath $spec -Raw
                $node = $xml.SelectSingleNode('/*[local-name()="package"]/*[local-name()="metadata"]/*[local-name()="license"]')
                if ($null -ne $node) {
                    $license = $node.InnerText
                    if ($node.GetAttribute('type') -eq 'file') {
                        # Retain only the declared license within this exact package.
                        $package = Split-Path -Parent $spec
                        $source = [IO.Path]::GetFullPath((Join-Path $package $license))
                        if ($assets.libraries.Contains($library) -and
                            $assets.libraries[$library].files -ccontains $license.Replace('\','/') -and
                            ![IO.Path]::GetRelativePath($package, $source).StartsWith('..') -and
                            ![IO.Path]::IsPathRooted($license) -and (Test-Path -LiteralPath $source -PathType Leaf)) {
                            $license = "$id-$release-LICENSE.txt"
                            Copy-Item -LiteralPath $source -Destination "$inventory/$license"
                        } else { $license = 'License file unavailable - review required' }
                    }
                }
                break
            }
        }
        [ordered]@{ application = $Name; dependency = $id; version = $release; kind = $type; license = $license }
    }
}

function Get-ContentHashes([string]$Root) {
    $hashes = [Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
    foreach ($file in Get-ChildItem -LiteralPath $Root -Recurse -Force -File) {
        $key = [IO.Path]::GetRelativePath($Root, $file.FullName).Replace('\','/')
        $hashes.Add($key, (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant())
    }
    return $hashes
}

function Assert-PackageContents([string]$Root) {
    $found = Get-ContentHashes $Root
    if ($found.Count -ne $expected.Count) { throw "Wrong file count in $artifact" }
    foreach ($entry in $expected.GetEnumerator()) {
        if (!$found.ContainsKey($entry.Key) -or $found[$entry.Key] -ne $entry.Value) {
            throw "Missing or changed file in $artifact - $($entry.Key)"
        }
    }
}

$artifact = "MatrixHub.Desktop-$Version-$Rid-unsigned-test.$extension"
$stageName = ".work-$([guid]::NewGuid().ToString('N'))"
$work = Join-Path $output $stageName
$payload = Join-Path $work 'payload'
$verify = Join-Path $work 'verify'
$archive = Join-Path $work $artifact
$bundle = 'Matrix Hub Test.app'
$application = if ($IsMacOS) { "$payload/$bundle/Contents/MacOS" } elseif ($IsLinux) {
    "$payload/opt/matrixhub-desktop-test"
} else { $payload }
$inventory = if ($IsMacOS) { "$payload/$bundle/Contents/Resources/inventory" } else { "$application/inventory" }

foreach ($item in $artifact, "$artifact.sha256") {
    if (Test-Path -LiteralPath "$output/$item") { throw "Preserving existing $item. Use a fresh build directory." }
}
$revision = Invoke-PackageTool git @('-C', $repo, 'rev-parse', '--verify', 'HEAD')
function Assert-ReviewedSource {
    $top = Invoke-PackageTool git @('-C', $repo, 'rev-parse', '--show-toplevel')
    $changes = Invoke-PackageTool git @('-C', $repo, 'status', '--porcelain', '--', 'desktop', 'LICENSE')
    $current = Invoke-PackageTool git @('-C', $repo, 'rev-parse', '--verify', 'HEAD')
    if ([IO.Path]::GetFullPath($top) -ne [IO.Path]::GetFullPath($repo) -or $changes -or $current -ne $revision) {
        throw 'Build packages from an unchanged checkout of the intended revision.'
    }
}
Assert-ReviewedSource
$null = [IO.Directory]::CreateDirectory($output)
$null = New-Item -Path $work -ItemType Directory
$null = [IO.Directory]::CreateDirectory($inventory)
Publish-DesktopProject "$desktop/App/MatrixHub.Desktop.csproj" $application 'MatrixHub.Desktop'
if ($IsWindows) {
    Publish-DesktopProject "$desktop/windows/Client/Client.csproj" "$application/sender" 'MatrixHub'
}
Copy-Item -LiteralPath "$repo/LICENSE" -Destination $inventory
Copy-Item -LiteralPath $icon -Destination $inventory
$dotnet = Get-Item -LiteralPath (Get-Command dotnet -CommandType Application | Select-Object -First 1).Source
$dotnetRoot = $dotnet.DirectoryName
if ($dotnet.LinkType -eq 'SymbolicLink') {
    $dotnetRoot = Split-Path -Parent ([IO.Path]::GetFullPath(@($dotnet.Target)[0], $dotnetRoot))
}
foreach ($notice in 'LICENSE.txt', 'ThirdPartyNotices.txt') {
    $noticePath = Join-Path $dotnetRoot $notice
    if (Test-Path -LiteralPath $noticePath -PathType Leaf) {
        Copy-Item -LiteralPath $noticePath -Destination "$inventory/dotnet-sdk-$notice"
    }
}
$records = @(
    Get-DependencyRecords $application 'MatrixHub.Desktop' "$desktop/App"
    if ($IsWindows) { Get-DependencyRecords "$application/sender" 'MatrixHub' "$desktop/windows/Client" }
)
$report = [ordered]@{
    revision = $revision
    version = $Version
    rid = $Rid
    status = 'Unsigned test package. Dependency license review and platform qualification required before distribution.'
    dependencies = $records
}
Write-PackageText "$inventory/dependencies.json" ($report | ConvertTo-Json -Depth 5)
Assert-ReviewedSource

if ($IsLinux) {
    $debArch = if ($Rid -eq 'linux-arm64') { 'arm64' } else { 'amd64' }
    $debVersion = $Version -replace '^([0-9.]+)-', '$1~'
    $null = [IO.Directory]::CreateDirectory("$payload/DEBIAN")
    $null = [IO.Directory]::CreateDirectory("$payload/usr/share/applications")
    Export-IconSize 256 "$application/MatrixHub.png"
    Write-PackageText "$payload/DEBIAN/control" @"
Package: matrixhub-desktop-test
Version: $debVersion
Section: video
Priority: optional
Architecture: $debArch
Maintainer: Matrix Hub Developers
Depends: ca-certificates, tzdata, libc6, libgcc-s1, libgssapi-krb5-2, libstdc++6, zlib1g, libssl3t64 | libssl3, libicu78 | libicu76 | libicu74 | libicu72 | libicu70, libx11-6, libice6, libsm6, libfontconfig1, libsecret-tools
Description: Matrix Hub desktop controller (unsigned test build)
"@
    Write-PackageText "$payload/usr/share/applications/matrixhub-desktop-test.desktop" @'
[Desktop Entry]
Type=Application
Name=Matrix Hub (Unsigned Test)
Exec=/opt/matrixhub-desktop-test/MatrixHub.Desktop
Icon=/opt/matrixhub-desktop-test/MatrixHub.png
Terminal=false
Categories=AudioVideo;Video;
'@
} elseif ($IsMacOS) {
    $contents = "$payload/$bundle/Contents"
    $numericVersion = $Version.Split('-')[0]
    Write-PackageText "$contents/Info.plist" @"
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>Matrix Hub Test</string>
    <key>CFBundleDisplayName</key><string>Matrix Hub (Unsigned Test)</string>
    <key>CFBundleIdentifier</key><string>io.github.ryan-haver.matrixhub.desktop.test</string>
    <key>CFBundleExecutable</key><string>MatrixHub.Desktop</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleVersion</key><string>$numericVersion</string>
    <key>CFBundleShortVersionString</key><string>$numericVersion</string>
    <key>CFBundleIconFile</key><string>MatrixHub.icns</string>
    <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
"@
    Invoke-PackageTool plutil @('-lint', "$contents/Info.plist")
    $iconSet = "$work/MatrixHub.iconset"
    $null = [IO.Directory]::CreateDirectory($iconSet)
    foreach ($size in 16, 32, 128, 256) {
        Export-IconSize $size "$iconSet/icon_$($size)x$size.png"
        if ($size -lt 256) { Export-IconSize ($size * 2) "$iconSet/icon_$($size)x$($size)@2x.png" }
    }
    Invoke-PackageTool iconutil @('-c', 'icns', $iconSet, '-o', "$contents/Resources/MatrixHub.icns")
}

# Include a standard checksum list relative to the payload root. DEBIAN is
# metadata only, extracted separately for the build-time archive comparison.
$hashes = Get-ContentHashes $payload
$lines = foreach ($name in ($hashes.Keys | Sort-Object -CaseSensitive)) {
    if (!$name.StartsWith('DEBIAN/')) { "$($hashes[$name])  $name" }
}
Write-PackageText "$inventory/SHA256SUMS" ($lines -join [char]10)
$expected = Get-ContentHashes $payload
if ($IsWindows) {
    [IO.Compression.ZipFile]::CreateFromDirectory($payload, $archive)
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, $verify)
    Assert-PackageContents $verify
} elseif ($IsLinux) {
    Invoke-PackageTool dpkg-deb @('--root-owner-group', '--build', $payload, $archive)
    Invoke-PackageTool dpkg-deb @('--raw-extract', $archive, $verify)
    Assert-PackageContents $verify
    Invoke-PackageTool /bin/test @('-x', "$verify/opt/matrixhub-desktop-test/MatrixHub.Desktop")
    if ($AppImage) {
        . "$PSScriptRoot/AppImage.ps1"
        Build-AppImage
    }
} else {
    Invoke-PackageTool hdiutil @('create', '-volname', 'Matrix Hub Test', '-srcfolder', $payload, '-format', 'UDZO', $archive)
    Invoke-PackageTool hdiutil @('verify', $archive)
    $null = [IO.Directory]::CreateDirectory($verify)
    Invoke-PackageTool hdiutil @('attach', '-readonly', '-nobrowse', '-mountpoint', $verify, $archive)
    try {
        # Only compare the app. Disk images can contain filesystem metadata.
        $expected = Get-ContentHashes "$payload/$bundle"
        Assert-PackageContents "$verify/$bundle"
        $executable = "$verify/$bundle/Contents/MacOS/MatrixHub.Desktop"
        Invoke-PackageTool /bin/test @('-x', $executable)
    } finally {
        Invoke-PackageTool hdiutil @('detach', $verify)
    }
}

$checksum = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
Write-PackageText "$archive.sha256" "$checksum  $artifact"
[IO.File]::Move($archive, "$output/$artifact")
[IO.File]::Move("$archive.sha256", "$output/$artifact.sha256")
# Never clean up a failed build or a mount that could not be detached.
$resolved = (Resolve-Path -LiteralPath $work).ProviderPath
if ($resolved -cne [IO.Path]::GetFullPath((Join-Path $output $stageName)) -or
    ((Get-Item -Force -LiteralPath $resolved).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Unexpected staging directory. Preserving the build files.'
}
Remove-Item -LiteralPath $resolved -Recurse -Force
Write-Output "Verified unsigned test package $output/$artifact ($checksum)"
