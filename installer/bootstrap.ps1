<#
.SYNOPSIS
One-liner bootstrap installer for hybrid-computer-use (published as install.ps1 in GitHub Releases).

Usage:
  irm https://github.com/HLenu/hybrid-computer-use/releases/latest/download/install.ps1 | iex
  $env:AGY_INSTALL_SILENT='1'; irm https://github.com/HLenu/hybrid-computer-use/releases/latest/download/install.ps1 | iex
#>
$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$repo = if ($env:AGY_RELEASE_REPO) { $env:AGY_RELEASE_REPO.Trim() } else { "HLenu/hybrid-computer-use" }
if ($repo -notmatch '^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$') {
    throw "Invalid AGY_RELEASE_REPO format: '$repo'"
}

$tag = if ($env:AGY_VERSION) { $env:AGY_VERSION.Trim() } else { "" }
if (-not $tag) {
    $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/releases/latest" -Headers @{ "User-Agent" = "HybridComputerUse-Bootstrap" }
    $tag = [string]$rel.tag_name
}
if ($tag -notmatch '^v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$') {
    throw "Invalid release tag format: '$tag'"
}
$ver = $tag.TrimStart("v")
$zipName = "HybridComputerUse-v$ver-win-x64.zip"
$encodedTag = [System.Uri]::EscapeDataString($tag)
$encodedZip = [System.Uri]::EscapeDataString($zipName)
$baseUrl = "https://github.com/$repo/releases/download/$encodedTag"

$stage = Join-Path $env:TEMP ("HybridComputerUse_Bootstrap_" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $stage -Force | Out-Null
try {
    # Download to fixed staging filenames to prevent any path traversal or filename injection.
    $zipPath = Join-Path $stage "bundle.zip"
    $sumPath = Join-Path $stage "SHA256SUMS.txt"
    Write-Output "Downloading $zipName ($tag)..."
    Invoke-WebRequest -Uri "$baseUrl/$encodedZip" -OutFile $zipPath -UseBasicParsing
    Invoke-WebRequest -Uri "$baseUrl/SHA256SUMS.txt" -OutFile $sumPath -UseBasicParsing

    # Strictly verify SHA-256 checksum before extracting!
    $expectedHash = ""
    foreach ($line in (Get-Content -LiteralPath $sumPath -Encoding UTF8)) {
        if ($line -match '^\s*([0-9A-Fa-f]{64})\s+\*?(.+?)\s*$') {
            if ($matches[2].Trim() -eq $zipName) {
                $expectedHash = $matches[1].ToLowerInvariant()
                break
            }
        }
    }
    if (-not $expectedHash) {
        throw "SHA256SUMS.txt does not contain checksum for $zipName."
    }
    $actualHash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $expectedHash) {
        throw "SHA-256 verification FAILED for $zipName (expected=$expectedHash, actual=$actualHash)."
    }
    Write-Output "SHA-256 verified: $actualHash"

    $extractDir = Join-Path $stage "bundle"
    Expand-Archive -LiteralPath $zipPath -DestinationPath $extractDir -Force

    $installerPs1 = Join-Path $extractDir "Install-HybridComputerUse.ps1"
    $psArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $installerPs1)
    if ($env:AGY_INSTALL_SILENT -eq "1") { $psArgs += "-Silent" }
    if ($env:AGY_SKIP_CHILD_SESSION -eq "1") { $psArgs += "-SkipChildSession" }
    if ($env:AGY_ENABLE_CHILD_SESSION -eq "1") { $psArgs += "-EnableChildSession" }
    if ($env:AGY_CLIENTS) { $psArgs += @("-Clients", $env:AGY_CLIENTS) }

    & powershell.exe @psArgs
    exit $LASTEXITCODE
} finally {
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
}
