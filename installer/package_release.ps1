<#
.SYNOPSIS
Builds the self-contained, zero-prerequisite GitHub Release bundle for hybrid-computer-use.

Outputs into dist/:
- HybridComputerUse-v<version>-win-x64.zip  (official signed Python 3.12.10 Embeddable + pure-stdlib source + native C# source + GUI/Silent Installer)
- install.ps1                               (one-liner SHA-256-verified bootstrapper)
- SHA256SUMS.txt                            (SHA-256 checksums for all release artifacts)
#>
[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$OutDir = "",
    [string]$PythonEmbedCache = ""
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)

$PythonVersion = "3.12.10"
$PythonEmbedUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"
$PythonEmbedSha256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"

$repoRoot = Split-Path -Parent $PSScriptRoot
$initText = Get-Content -LiteralPath (Join-Path $repoRoot "src\agy_computer\__init__.py") -Raw -Encoding UTF8
if ($initText -match '__version__\s*=\s*["'']([^"'']+)["'']') {
    $pkgVersion = $matches[1]
} else {
    throw "Could not parse __version__ from src/agy_computer/__init__.py"
}
$pyprojectText = Get-Content -LiteralPath (Join-Path $repoRoot "pyproject.toml") -Raw -Encoding UTF8
if ($pyprojectText -match '(?m)^version\s*=\s*["'']([^"'']+)["'']') {
    $pyprojectVersion = $matches[1]
    if ($pyprojectVersion -ne $pkgVersion) {
        throw "Version mismatch: pyproject.toml ('$pyprojectVersion') != src/agy_computer/__init__.py ('$pkgVersion')."
    }
}
if ($Version) {
    $Version = $Version.Trim().TrimStart("v")
    if ($Version -ne $pkgVersion) {
        throw "Requested release version '$Version' does not match packaged __version__ '$pkgVersion' in src/agy_computer/__init__.py."
    }
} else {
    $Version = $pkgVersion
}
if (-not $OutDir) { $OutDir = Join-Path $repoRoot "dist" }
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null

$cacheZip = if ($PythonEmbedCache) { $PythonEmbedCache } else { Join-Path $env:TEMP "python-$PythonVersion-embed-amd64.zip" }
$needDownload = $true
if (Test-Path -LiteralPath $cacheZip) {
    $cachedHash = (Get-FileHash -LiteralPath $cacheZip -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($cachedHash -eq $PythonEmbedSha256) {
        $needDownload = $false
    } else {
        Write-Warning "Cached Python embeddable failed SHA-256 (partial/stale download); re-downloading..."
        Remove-Item -LiteralPath $cacheZip -Force -ErrorAction SilentlyContinue
    }
}
if ($needDownload) {
    $tmpDownload = "$cacheZip." + [Guid]::NewGuid().ToString("N") + ".part"
    try {
        Write-Output "Downloading official Python $PythonVersion embeddable runtime..."
        Invoke-WebRequest -Uri $PythonEmbedUrl -OutFile $tmpDownload -UseBasicParsing
        $dlHash = (Get-FileHash -LiteralPath $tmpDownload -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($dlHash -ne $PythonEmbedSha256) {
            throw "Python embeddable SHA-256 mismatch! expected=$PythonEmbedSha256 actual=$dlHash"
        }
        Move-Item -LiteralPath $tmpDownload -Destination $cacheZip -Force
    } finally {
        if (Test-Path -LiteralPath $tmpDownload) {
            Remove-Item -LiteralPath $tmpDownload -Force -ErrorAction SilentlyContinue
        }
    }
}
$actualPyHash = (Get-FileHash -LiteralPath $cacheZip -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actualPyHash -ne $PythonEmbedSha256) {
    throw "Python embeddable SHA-256 mismatch! expected=$PythonEmbedSha256 actual=$actualPyHash"
}
Write-Output "Verified official Python $PythonVersion embeddable SHA-256: $actualPyHash"

$stage = Join-Path $env:TEMP ("HybridComputerUse_Pkg_" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $stage -Force | Out-Null
try {
    $rtPyDir = Join-Path $stage "runtime\python"
    New-Item -ItemType Directory -Path $rtPyDir -Force | Out-Null
    Expand-Archive -LiteralPath $cacheZip -DestinationPath $rtPyDir -Force

    # Verify python.exe is validly Authenticode-signed by Python Software Foundation
    $pyExe = Join-Path $rtPyDir "python.exe"
    $sig = Get-AuthenticodeSignature -FilePath $pyExe
    if ($sig.Status -ne "Valid") {
        Write-Warning "Authenticode status for bundled python.exe: $($sig.Status)"
    } else {
        Write-Output "Verified Authenticode signature on python.exe: $($sig.SignerCertificate.Subject)"
    }

    # Pre-configure python312._pth so portable bundle works even before installation
    $pthFile = Join-Path $rtPyDir "python312._pth"
    if (Test-Path $pthFile) {
        $lines = @(Get-Content -LiteralPath $pthFile -Encoding UTF8 | ForEach-Object {
            if ($_.Trim() -eq "#import site") { "import site" } else { $_ }
        })
        if ($lines -notcontains "..\..\app\src") { $lines += "..\..\app\src" }
        [System.IO.File]::WriteAllText($pthFile, ($lines -join "`r`n") + "`r`n", $utf8NoBom)
    }

    # Copy clean pure-Python source (no __pycache__, no *.egg-info)
    $appSrcPkg = Join-Path $stage "app\src\agy_computer"
    New-Item -ItemType Directory -Path $appSrcPkg -Force | Out-Null
    Get-ChildItem -Path (Join-Path $repoRoot "src\agy_computer") -Filter "*.py" -File | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $appSrcPkg -Force
    }

    # Copy native C# source + manifest + build script (compiled locally on user's machine via in-box signed csc.exe)
    $appNative = Join-Path $stage "app\native"
    New-Item -ItemType Directory -Path $appNative -Force | Out-Null
    Get-ChildItem -Path (Join-Path $repoRoot "native") -File | Where-Object {
        $_.Extension -in @(".cs", ".ps1", ".manifest")
    } | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $appNative -Force
    }

    # Copy provisioning & rollback scripts
    $appScripts = Join-Path $stage "app\scripts"
    New-Item -ItemType Directory -Path $appScripts -Force | Out-Null
    Get-ChildItem -Path (Join-Path $repoRoot "scripts") -Filter "*.ps1" -File | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $appScripts -Force
    }

    # Copy docs & skill
    foreach ($doc in @("SKILL.md", "LICENSE", "README.md", "README_CN.md")) {
        $p = Join-Path $repoRoot $doc
        if (Test-Path $p) { Copy-Item -LiteralPath $p -Destination (Join-Path $stage "app\$doc") -Force }
    }

    # Copy installer & uninstaller entrypoints to bundle root (UTF-8 with BOM on .ps1 for Windows PowerShell 5.1 CJK safety)
    $utf8Bom = [System.Text.UTF8Encoding]::new($true)
    foreach ($inst in @("Install.cmd", "Install-HybridComputerUse.ps1", "Uninstall.cmd", "Uninstall-HybridComputerUse.ps1")) {
        $srcInst = Join-Path $PSScriptRoot $inst
        $dstInst = Join-Path $stage $inst
        if ($inst.EndsWith(".ps1")) {
            $txt = Get-Content -LiteralPath $srcInst -Raw -Encoding UTF8
            [System.IO.File]::WriteAllText($dstInst, $txt, $utf8Bom)
        } else {
            Copy-Item -LiteralPath $srcInst -Destination $dstInst -Force
        }
    }

    # Record signed/verified bundle manifest hashes for privileged script integrity checks
    $setupHash = (Get-FileHash -LiteralPath (Join-Path $appScripts "setup_agent_env.ps1") -Algorithm SHA256).Hash.ToLowerInvariant()
    $cleanupHash = (Get-FileHash -LiteralPath (Join-Path $appScripts "cleanup_agent_env.ps1") -Algorithm SHA256).Hash.ToLowerInvariant()
    $bundleManifest = @{
        schemaVersion = 1
        product = "HybridComputerUse"
        version = $Version
        setupScriptSha256 = $setupHash
        cleanupScriptSha256 = $cleanupHash
    } | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText((Join-Path $stage "bundle_manifest.json"), $bundleManifest + "`n", $utf8NoBom)

    $zipName = "HybridComputerUse-v$Version-win-x64.zip"
    $zipOut = Join-Path $OutDir $zipName
    if (Test-Path -LiteralPath $zipOut) { Remove-Item -LiteralPath $zipOut -Force }
    Compress-Archive -Path (Join-Path $stage "*") -DestinationPath $zipOut -CompressionLevel Optimal

    # Copy one-liner bootstrap script as install.ps1
    $installOut = Join-Path $OutDir "install.ps1"
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot "bootstrap.ps1") -Destination $installOut -Force

    # Generate SHA256SUMS.txt
    $sumLines = New-Object System.Collections.Generic.List[string]
    foreach ($artifact in @($zipName, "install.ps1")) {
        $h = (Get-FileHash -LiteralPath (Join-Path $OutDir $artifact) -Algorithm SHA256).Hash.ToLowerInvariant()
        $sumLines.Add("$h  $artifact")
    }
    [System.IO.File]::WriteAllText((Join-Path $OutDir "SHA256SUMS.txt"), ($sumLines -join "`n") + "`n", $utf8NoBom)

    Write-Output ""
    Write-Output "Release artifacts built in ${OutDir}:"
    Get-ChildItem $OutDir | Format-Table Name, Length, LastWriteTime -AutoSize
} finally {
    Remove-Item -Recurse -Force $stage -ErrorAction SilentlyContinue
}
