# Invoked by Build.ps1 for Linux only, after verification of the DEB.
# Build a type 2 AppImage from the identical application folder. The pinned
# runtime is data here. Verification reads the filesystem without executing it.
function Get-PinnedFile([string]$Uri, [string]$Filename, [string]$Digest) {
    Invoke-WebRequest -Uri $Uri -OutFile $Filename -MaximumRetryCount 2 -TimeoutSec 90
    if ((Get-FileHash -LiteralPath $Filename -Algorithm SHA256).Hash -ne $Digest) {
        throw 'Unexpected AppImage dependency checksum.'
    }
}

function Build-AppImage {
    $basename = [IO.Path]::GetFileNameWithoutExtension($artifact)
    $name = "$basename.AppImage"
    foreach ($path in $name, "$name.sha256") {
        if (Test-Path -LiteralPath "$output/$path") { throw "Preserving existing $path." }
    }
    $arch, $pin = if ($Rid -eq 'linux-arm64') {
        'aarch64', '00cbdfcf917cc6c0ff6d3347d59e0ca1f7f45a6df1a428a0d6d8a78664d87444'
    } else {
        'x86_64', '2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d'
    }
    $tag = '20251108'
    $runtime = "$work/runtime-$arch"
    $dir = "$work/AppDir"
    $null = [IO.Directory]::CreateDirectory($dir)
    Copy-Item -LiteralPath $application -Destination "$dir/app" -Recurse -Force
    Copy-Item -LiteralPath "$application/MatrixHub.png" -Destination "$dir/MatrixHub.png"
    Copy-Item -LiteralPath "$application/MatrixHub.png" -Destination "$dir/.DirIcon"
    $entry = Get-Content -Raw -LiteralPath "$payload/usr/share/applications/matrixhub-desktop-test.desktop"
    Write-PackageText "$dir/MatrixHub.desktop" ($entry.Replace('/opt/matrixhub-desktop-test/', '').Replace('Icon=MatrixHub.png', 'Icon=MatrixHub'))
    Write-PackageText "$dir/AppRun" @'
#!/bin/sh
exec "$APPDIR/app/MatrixHub.Desktop" "$@"
'@
    Invoke-PackageTool chmod @('0755', "$dir/AppRun", "$dir/app/MatrixHub.Desktop")
    Get-PinnedFile "https://github.com/AppImage/type2-runtime/releases/download/$tag/runtime-$arch" $runtime $pin
    Assert-AppHost $runtime
    Get-PinnedFile "https://raw.githubusercontent.com/AppImage/type2-runtime/$tag/LICENSE" "$dir/app/inventory/AppImage-LICENSE" 'AA154FC9070614BBE7921F89DB11EFD1DBA7A1F3A41685958110E2230F9C0CA1'
    Write-PackageText "$dir/app/inventory/runtime.txt" "AppImage/type2-runtime $tag runtime-$arch SHA256 $pin"
    # DEB inventory paths are relative to the package root. Rebuild them for this layout.
    $items = Get-ContentHashes $dir
    $checks = foreach ($file in ($items.Keys | Sort-Object -CaseSensitive)) {
        if ($file -ne 'app/inventory/SHA256SUMS') { "$($items[$file])  $file" }
    }
    Write-PackageText "$dir/app/inventory/SHA256SUMS" ($checks -join [char]10)
    $expected = Get-ContentHashes $dir
    $image = "$work/$name"
    Invoke-PackageTool mksquashfs @($dir, "$work/data.squashfs", '-all-root', '-noappend', '-no-progress', '-comp', 'gzip')
    $stream = [IO.File]::Open($image, 'CreateNew', 'Write')
    try {
        foreach ($part in $runtime, "$work/data.squashfs") {
            $inputFile = [IO.File]::OpenRead($part)
            try { $inputFile.CopyTo($stream) } finally { $inputFile.Dispose() }
        }
    } finally { $stream.Dispose() }
    Invoke-PackageTool chmod @('0755', $image)
    $offset = (Get-Item -LiteralPath $runtime).Length
    Invoke-PackageTool unsquashfs @('-no-progress', '-offset', "$offset", '-dest', "$work/extracted", $image)
    Assert-PackageContents "$work/extracted"
    Invoke-PackageTool /bin/test @('-x', "$work/extracted/AppRun")
    Invoke-PackageTool /bin/test @('-x', "$work/extracted/app/MatrixHub.Desktop")
    $digest = (Get-FileHash -LiteralPath $image -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-PackageText "$image.sha256" "$digest  $name"
    [IO.File]::Move($image, "$output/$name")
    [IO.File]::Move("$image.sha256", "$output/$name.sha256")
    Write-Output "Verified unsigned test package $output/$name ($digest)"
}
