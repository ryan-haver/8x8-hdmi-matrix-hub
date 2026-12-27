# Build only. No installer, device enumeration, startup change or live client is run.
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    foreach ($test in 'Checks', 'PresenterChecks', 'ClientChecks') {
        dotnet run --configuration Release --project "$test/$test.csproj"
        if ($LASTEXITCODE -ne 0) { throw "$test failed" }
    }
    $destination = Join-Path $PSScriptRoot 'build/package'
    dotnet publish Client/Client.csproj --configuration Release --no-self-contained --output $destination
    if ($LASTEXITCODE -ne 0) { throw 'Publish failed' }
    $guide = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'README.md')
    $guide = $guide.Replace('../../docs/planning/MULTI_MATRIX_UPGRADE.md', 'Upgrade.md').Replace('../../docs/FIRST_SHARED_SCENE.md', 'Recovery.md').Replace('Presenter/README.md', 'Presenter.md')
    Set-Content -LiteralPath (Join-Path $destination 'README.md') -Encoding UTF8 -Value $guide
    Copy-Item -LiteralPath 'Presenter/README.md' -Destination (Join-Path $destination 'Presenter.md')
    Copy-Item -LiteralPath '../../docs/planning/MULTI_MATRIX_UPGRADE.md' -Destination (Join-Path $destination 'Upgrade.md')
    Copy-Item -LiteralPath '../../docs/FIRST_SHARED_SCENE.md' -Destination (Join-Path $destination 'Recovery.md')
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Install.ps1') -Destination $destination
    Write-Output "Checked Windows client in $destination"
} finally {
    Pop-Location
}
