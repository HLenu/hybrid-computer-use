<#
.SYNOPSIS
One-click GUI + Silent Installer for hybrid-computer-use (agy-windows-computer MCP).

Zero Git / Python / pip prerequisites when launched from the GitHub Release portable bundle:
- Bundles official signed Python Embeddable + pure-stdlib Python source
- Compiles the 5 native x64 helpers locally in ~3s with Windows in-box signed csc.exe
- Optional single-UAC provisioning of least-privilege AgyDesktopAgent for Child Session
- Auto-configures Antigravity, Claude Desktop, Cursor, Codex CLI, and Claude Code (+ SKILL.md)
- Runs end-to-end Doctor health check (MCP 25 tools + Sandbox smoke + Child Session ACL check)
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "",
    [string]$Clients = "auto",
    [ValidateSet("auto", "child_session", "sandbox", "hidden_desktop")]
    [string]$Backend = "auto",
    [switch]$EnableChildSession,
    [switch]$MinimalShell,
    [switch]$SkipChildSession,
    [switch]$SkipSandboxCheck,
    [switch]$NoSkill,
    [switch]$Silent,
    [string]$HomeDir = "",
    [string]$AppDataDir = "",
    [string]$LocalAppDataDir = ""
)

$ErrorActionPreference = "Stop"
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $p = New-Object Security.Principal.WindowsPrincipal($id)
    return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-AdminProtectedPath {
    param([string]$Path, [switch]$ExpectFile, [switch]$AncestorOnly)
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if (-not $item) { return $false }
    if ($ExpectFile -and $item.PSIsContainer) { return $false }
    if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { return $false }

    $trustedSids = @(
        "S-1-5-18", # NT AUTHORITY\SYSTEM
        "S-1-5-32-544", # BUILTIN\Administrators
        "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464" # TrustedInstaller
    )
    $acl = Get-Acl -LiteralPath $Path
    $ownerSid = $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    if ($trustedSids -notcontains $ownerSid) { return $false }

    # Ancestors above immediate parent: reject any effective (non-InheritOnly) DeleteChild|Delete|ChangePerm|TakeOwnership|GenericAll (0x100D0040)
    # File + immediate parent: reject any write/append/delete/ACL-mutation bits (0x500D0156)
    $writeMask = if ($AncestorOnly) { 0x100D0040 } else { 0x500D0156 }
    foreach ($rule in $acl.Access) {
        if ($rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow) { continue }
        if ($AncestorOnly -and (($rule.PropagationFlags -band [System.Security.AccessControl.PropagationFlags]::InheritOnly) -ne 0)) { continue }
        if (([int64]$rule.FileSystemRights -band [int64]$writeMask) -eq 0) { continue }
        try {
            $sid = $rule.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value
        } catch {
            return $false
        }
        if ($trustedSids -notcontains $sid) { return $false }
    }
    return $true
}

function Test-AdminProtectedFile {
    param([string]$Path)
    $fullPath = [System.IO.Path]::GetFullPath($Path)
    if (-not (Test-AdminProtectedPath -Path $fullPath -ExpectFile)) { return $false }
    $parent = Split-Path -Parent $fullPath
    if (-not $parent) { return $false }
    if (-not (Test-AdminProtectedPath -Path $parent)) { return $false }
    $anc = Split-Path -Parent $parent
    while (-not [string]::IsNullOrWhiteSpace($anc)) {
        if (-not (Test-AdminProtectedPath -Path $anc -AncestorOnly)) { return $false }
        $next = Split-Path -Parent $anc
        if ($next -eq $anc) { break }
        $anc = $next
    }
    return $true
}

function Escape-CmdLiteral {
    param([string]$Value)
    if ($null -eq $Value) { return "" }
    return $Value.Replace("%", "%%")
}

function Assert-SafeInstallDir {
    param([string]$TargetDir)
    if ([string]::IsNullOrWhiteSpace($TargetDir)) {
        throw "InstallDir cannot be empty."
    }
    $full = [System.IO.Path]::GetFullPath($TargetDir).TrimEnd('\')
    if ($full -match '^[A-Za-z]:$' -or $full.StartsWith('\\')) {
        throw "Refusing to install directly into a drive root or UNC share: $full"
    }

    $blockedDirs = New-Object System.Collections.Generic.HashSet[string]([StringComparer]::OrdinalIgnoreCase)
    foreach ($candidate in @(
        $env:USERPROFILE,
        $env:APPDATA,
        $env:LOCALAPPDATA,
        $env:TEMP,
        $env:WINDIR,
        $env:SystemRoot,
        $env:ProgramFiles,
        ${env:ProgramFiles(x86)},
        $env:ProgramData,
        [Environment]::GetFolderPath("Desktop"),
        [Environment]::GetFolderPath("MyDocuments"),
        (Join-Path $env:USERPROFILE "Downloads")
    )) {
        if (-not [string]::IsNullOrWhiteSpace($candidate)) {
            [void]$blockedDirs.Add([System.IO.Path]::GetFullPath($candidate).TrimEnd('\'))
        }
    }
    if ($blockedDirs.Contains($full)) {
        throw "Refusing to install directly into shared/system folder '$full'. Use a dedicated subfolder such as '$full\HybridComputerUse'."
    }

    if (Test-Path -LiteralPath $full) {
        $existingItems = @(Get-ChildItem -LiteralPath $full -Force -ErrorAction SilentlyContinue)
        $manifestPath = Join-Path $full "install_manifest.json"
        if ($existingItems.Count -gt 0) {
            if (-not (Test-Path -LiteralPath $manifestPath)) {
                throw "Refusing to install into non-empty unowned directory '$full' (missing install_manifest.json). Choose an empty directory or a dedicated subfolder."
            }
            try {
                $existingManifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
            } catch {
                throw "Refusing to install into '$full': existing install_manifest.json is unreadable or invalid JSON."
            }
            if ($existingManifest.product -ne "HybridComputerUse") {
                throw "Refusing to install into '$full': install_manifest.json belongs to a different product ('$($existingManifest.product)')."
            }
            if ([string]::IsNullOrWhiteSpace([string]$existingManifest.installDir)) {
                throw "Refusing to install into '$full': install_manifest.json is missing installDir."
            }
            $manifestDir = [System.IO.Path]::GetFullPath([string]$existingManifest.installDir).TrimEnd('\')
            if ($manifestDir -ine $full) {
                throw "Refusing to install into '$full': install_manifest.json installDir ('$manifestDir') does not match target directory."
            }
        }
    }
    return $full
}

function Resolve-SourceLayout {
    param([string]$ScriptDir)
    # Case 1: Extracted Release bundle (runtime\python + app\src + app\native + app\scripts + app\SKILL.md)
    $bundledApp = Join-Path $ScriptDir "app"
    if ((Test-Path -LiteralPath (Join-Path $bundledApp "src\agy_computer")) -and (Test-Path -LiteralPath (Join-Path $bundledApp "native\build.ps1"))) {
        $rtPy = Join-Path $ScriptDir "runtime\python\python.exe"
        $bmFile = Join-Path $ScriptDir "bundle_manifest.json"
        return @{
            Mode = "bundle"
            SrcDir = (Join-Path $bundledApp "src")
            NativeDir = (Join-Path $bundledApp "native")
            ScriptsDir = (Join-Path $bundledApp "scripts")
            SkillFile = (Join-Path $bundledApp "SKILL.md")
            LicenseFile = (Join-Path $bundledApp "LICENSE")
            BundledPythonDir = if (Test-Path -LiteralPath $rtPy) { (Join-Path $ScriptDir "runtime\python") } else { "" }
            BundleManifestFile = if (Test-Path -LiteralPath $bmFile) { $bmFile } else { "" }
        }
    }
    # Case 2: Running directly from git repository (<repo>\installer\Install-HybridComputerUse.ps1)
    $repoRoot = Split-Path -Parent $ScriptDir
    if ((Test-Path -LiteralPath (Join-Path $repoRoot "src\agy_computer")) -and (Test-Path -LiteralPath (Join-Path $repoRoot "native\build.ps1"))) {
        return @{
            Mode = "repo"
            SrcDir = (Join-Path $repoRoot "src")
            NativeDir = (Join-Path $repoRoot "native")
            ScriptsDir = (Join-Path $repoRoot "scripts")
            SkillFile = (Join-Path $repoRoot "SKILL.md")
            LicenseFile = (Join-Path $repoRoot "LICENSE")
            BundledPythonDir = ""
            BundleManifestFile = ""
        }
    }
    throw "Unable to locate hybrid-computer-use source layout beside $ScriptDir."
}

function Copy-DirectoryClean {
    param([string]$Source, [string]$Destination)
    $srcFull = [System.IO.Path]::GetFullPath($Source).TrimEnd('\')
    $dstFull = [System.IO.Path]::GetFullPath($Destination).TrimEnd('\')
    if ($srcFull -ieq $dstFull) {
        return
    }
    if ($dstFull.StartsWith($srcFull + "\", [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing recursive copy of '$srcFull' into descendant '$dstFull'."
    }
    if (Test-Path -LiteralPath $dstFull) {
        Remove-Item -LiteralPath $dstFull -Recurse -Force
    }
    New-Item -ItemType Directory -Path $dstFull -Force | Out-Null
    Get-ChildItem -LiteralPath $srcFull -Force | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $dstFull -Recurse -Force
    }
}

function Copy-FileIfDistinct {
    param([string]$Source, [string]$Destination)
    if (-not (Test-Path -LiteralPath $Source)) { return }
    $srcFull = [System.IO.Path]::GetFullPath($Source)
    $dstFull = [System.IO.Path]::GetFullPath($Destination)
    if ($srcFull -ieq $dstFull) { return }
    Copy-Item -LiteralPath $srcFull -Destination $dstFull -Force
}

function Configure-EmbeddedPth {
    param([string]$PythonDir)
    $pthFiles = @(Get-ChildItem -LiteralPath $PythonDir -Filter "python*._pth" -ErrorAction SilentlyContinue)
    foreach ($pth in $pthFiles) {
        $lines = @(Get-Content -LiteralPath $pth.FullName -Encoding UTF8)
        $out = New-Object System.Collections.Generic.List[string]
        $hasAppSrc = $false
        $hasImportSite = $false
        foreach ($line in $lines) {
            $trimmed = $line.Trim()
            if ($trimmed -eq "#import site" -or $trimmed -eq "import site") {
                if (-not $hasImportSite) {
                    $out.Add("import site")
                    $hasImportSite = $true
                }
                continue
            }
            if ($trimmed -eq "..\..\app\src") {
                $hasAppSrc = $true
            }
            $out.Add($line)
        }
        if (-not $hasAppSrc) { $out.Add("..\..\app\src") }
        if (-not $hasImportSite) { $out.Add("import site") }
        [System.IO.File]::WriteAllText($pth.FullName, ($out -join "`r`n") + "`r`n", $utf8NoBom)
    }
}

function Get-OverrideArgs {
    $extra = @()
    if ($HomeDir) { $extra += @("--home", $HomeDir) }
    if ($AppDataDir) { $extra += @("--appdata", $AppDataDir) }
    if ($LocalAppDataDir) { $extra += @("--localappdata", $LocalAppDataDir) }
    return $extra
}

function Invoke-InstallerCli {
    param(
        [string]$PythonExe,
        [string]$SrcPath,
        [string[]]$CliArgs
    )
    $prevPyPath = $env:PYTHONPATH
    try {
        if ($SrcPath) { $env:PYTHONPATH = $SrcPath }
        $allArgs = @("-m", "agy_computer.installer_cli") + $CliArgs
        $output = & $PythonExe @allArgs 2>&1
        $code = $LASTEXITCODE
        return @{
            ExitCode = $code
            Output = (($output | ForEach-Object { $_.ToString() }) -join "`n").Trim()
        }
    } finally {
        if ($null -eq $prevPyPath) { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue }
        else { $env:PYTHONPATH = $prevPyPath }
    }
}

function Assert-SystemPythonVersion {
    param([string]$PythonExe)
    & $PythonExe -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
    if ($LASTEXITCODE -ne 0) {
        $verStr = (& $PythonExe -c "import sys; print(sys.version.split()[0])" 2>$null) -join ""
        throw "Python 3.11+ is required for system-Python mode (detected '$verStr' at '$PythonExe'). Use the zero-prerequisite Release zip bundle or install Python 3.11+."
    }
}

function Invoke-ElevatedChildSessionSetup {
    param(
        [hashtable]$Layout,
        [string]$SetupScript,
        [string]$CleanupScript,
        [string]$AgentExe,
        [string]$EffectiveLocalAppData,
        [bool]$UseMinimalShell = $false,
        [scriptblock]$Log
    )
    $initiatingSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $handoffPath = "C:\ProgramData\AgyComputer\sessions\.cred_handoff_$([Guid]::NewGuid().ToString('N')).json"
    $adminSetup = "C:\ProgramData\AgyComputerAdmin\setup_agent_env.ps1"

    if (Test-IsAdmin) {
        $directArgs = @(
            "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", $SetupScript,
            "-HostUserSid", $initiatingSid,
            "-AgentExePath", $AgentExe,
            "-CleanupScriptSource", $CleanupScript
        )
        if ($UseMinimalShell) { $directArgs += "-MinimalShell" }
        $setupOut = & powershell @directArgs 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "setup_agent_env.ps1 failed:`n$($setupOut -join "`n")"
        }
        & $Log "      Child Session provisioned (zero-SYSTEM standard user ready)."
        return
    }

    try {
        if ((Test-Path -LiteralPath $adminSetup) -and (Test-AdminProtectedFile -Path $adminSetup)) {
            & $Log "      Requesting one-time UAC elevation for Admin-protected setup_agent_env.ps1..."
            $elevArgs = @(
                "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", "`"$adminSetup`"",
                "-HostUserSid", "`"$initiatingSid`"",
                "-AgentExePath", "`"$AgentExe`"",
                "-CredHandoffPath", "`"$handoffPath`""
            )
            if ($UseMinimalShell) { $elevArgs += "-MinimalShell" }
            $proc = Start-Process -FilePath "powershell.exe" `
                -ArgumentList $elevArgs -Verb RunAs -Wait -PassThru
            if ($proc.ExitCode -ne 0) {
                throw "Elevated setup_agent_env.ps1 exited with code $($proc.ExitCode)."
            }
        } else {
            # First-time provisioning: verify setup/cleanup hashes against bundle_manifest.json when in bundle mode
            if ($Layout.Mode -eq "bundle") {
                if (-not $Layout.BundleManifestFile -or (-not (Test-Path -LiteralPath $Layout.BundleManifestFile))) {
                    throw "Refusing to elevate user-writable setup_agent_env.ps1 without bundle_manifest.json or existing Admin-protected helper. Re-run from a fresh Release zip or run setup_agent_env.ps1 from an Administrator PowerShell."
                }
                $bm = Get-Content -LiteralPath $Layout.BundleManifestFile -Raw -Encoding UTF8 | ConvertFrom-Json
                $actualSetup = (Get-FileHash -LiteralPath $SetupScript -Algorithm SHA256).Hash.ToLowerInvariant()
                $actualCleanup = (Get-FileHash -LiteralPath $CleanupScript -Algorithm SHA256).Hash.ToLowerInvariant()
                if ($actualSetup -ne ([string]$bm.setupScriptSha256).ToLowerInvariant()) {
                    throw "setup_agent_env.ps1 SHA-256 does not match bundle_manifest.json; aborting elevation."
                }
                if ($actualCleanup -ne ([string]$bm.cleanupScriptSha256).ToLowerInvariant()) {
                    throw "cleanup_agent_env.ps1 SHA-256 does not match bundle_manifest.json; aborting elevation."
                }
                $expectedSetupHash = $actualSetup
                $expectedCleanupHash = $actualCleanup
            } else {
                $expectedSetupHash = (Get-FileHash -LiteralPath $SetupScript -Algorithm SHA256).Hash.ToLowerInvariant()
                $expectedCleanupHash = (Get-FileHash -LiteralPath $CleanupScript -Algorithm SHA256).Hash.ToLowerInvariant()
            }

            & $Log "      Requesting one-time UAC elevation (SHA-256 verified inside elevated context)..."
            $b64SetupSrc = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($SetupScript))
            $b64CleanupSrc = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($CleanupScript))
            $b64AgentExe = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($AgentExe))
            $b64Handoff = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($handoffPath))
            $minFlagLiteral = if ($UseMinimalShell) { "`$true" } else { "`$false" }
            $elevatedBody = @"
`$ErrorActionPreference = 'Stop'
`$dec = { param(`$s) [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(`$s)) }
`$setupSrc = & `$dec '$b64SetupSrc'
`$cleanupSrc = & `$dec '$b64CleanupSrc'
`$agentExe = & `$dec '$b64AgentExe'
`$handoff = & `$dec '$b64Handoff'
`$hostSid = '$initiatingSid'
`$expSetup = '$expectedSetupHash'
`$expCleanup = '$expectedCleanupHash'
`$useMinShell = $minFlagLiteral

`$adminDir = 'C:\ProgramData\AgyComputerAdmin'
if (Test-Path -LiteralPath `$adminDir) {
    `$rp = Get-Item -LiteralPath `$adminDir -Force
    if ((`$rp.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Refusing reparse point at `$adminDir"
    }
}
New-Item -ItemType Directory -Path `$adminDir -Force | Out-Null
`$sysSid = New-Object System.Security.Principal.SecurityIdentifier([System.Security.Principal.WellKnownSidType]::LocalSystemSid, `$null)
`$admSid = New-Object System.Security.Principal.SecurityIdentifier([System.Security.Principal.WellKnownSidType]::BuiltinAdministratorsSid, `$null)
`$inh = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'
`$prop = [System.Security.AccessControl.PropagationFlags]::None
`$allow = [System.Security.AccessControl.AccessControlType]::Allow
`$sec = New-Object System.Security.AccessControl.DirectorySecurity
`$sec.SetOwner(`$admSid)
`$sec.SetAccessRuleProtection(`$true, `$false)
`$sec.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(`$sysSid, 'FullControl', `$inh, `$prop, `$allow)))
`$sec.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(`$admSid, 'FullControl', `$inh, `$prop, `$allow)))
Set-Acl -LiteralPath `$adminDir -AclObject `$sec

`$sha = [System.Security.Cryptography.SHA256]::Create()
`$setupBytes = [System.IO.File]::ReadAllBytes(`$setupSrc)
`$actSetup = ([BitConverter]::ToString(`$sha.ComputeHash(`$setupBytes)).Replace('-', '')).ToLowerInvariant()
if (`$actSetup -ne `$expSetup) { throw "TOCTOU/integrity mismatch on setup_agent_env.ps1" }
`$cleanupBytes = [System.IO.File]::ReadAllBytes(`$cleanupSrc)
`$actCleanup = ([BitConverter]::ToString(`$sha.ComputeHash(`$cleanupBytes)).Replace('-', '')).ToLowerInvariant()
if (`$actCleanup -ne `$expCleanup) { throw "TOCTOU/integrity mismatch on cleanup_agent_env.ps1" }

`$stagedSetup = Join-Path `$adminDir 'setup_agent_env.ps1'
`$stagedCleanup = Join-Path `$adminDir 'cleanup_agent_env.ps1'
[System.IO.File]::WriteAllBytes(`$stagedSetup, `$setupBytes)
[System.IO.File]::WriteAllBytes(`$stagedCleanup, `$cleanupBytes)

`$params = @{
    HostUserSid = `$hostSid
    AgentExePath = `$agentExe
    CleanupScriptSource = `$stagedCleanup
    CredHandoffPath = `$handoff
}
if (`$useMinShell) { `$params['MinimalShell'] = `$true }
& `$stagedSetup @params
exit `$LASTEXITCODE
"@
            $encCmd = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($elevatedBody))
            $proc = Start-Process -FilePath "powershell.exe" `
                -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", $encCmd) `
                -Verb RunAs -Wait -PassThru
            if ($proc.ExitCode -ne 0) {
                throw "Elevated setup_agent_env.ps1 exited with code $($proc.ExitCode)."
            }
        }

        # If alternate-admin UAC occurred, seal the staged handoff payload into the initiating user's CurrentUser DPAPI
        if (Test-Path -LiteralPath $handoffPath) {
            Add-Type -AssemblyName System.Security
            $plainBytes = [System.IO.File]::ReadAllBytes($handoffPath)
            $credDir = Join-Path $EffectiveLocalAppData "AgyComputer"
            New-Item -ItemType Directory -Path $credDir -Force | Out-Null
            $credFile = Join-Path $credDir "agent_cred.dpapi"
            $encBytes = [System.Security.Cryptography.ProtectedData]::Protect(
                $plainBytes, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser
            )
            [System.IO.File]::WriteAllBytes($credFile, $encBytes)
            & $Log "      Alternate-admin UAC credential sealed to initiating user's CurrentUser DPAPI."
        }
    } finally {
        if (Test-Path -LiteralPath $handoffPath) {
            Remove-Item -LiteralPath $handoffPath -Force -ErrorAction SilentlyContinue
        }
    }
    & $Log "      Child Session provisioned via one-time UAC."
}

function Invoke-CoreInstall {
    param(
        [hashtable]$Layout,
        [string]$TargetDir,
        [string]$SelectedClients,
        [string]$SelectedBackend,
        [bool]$SetupChildSession,
        [bool]$UseMinimalShell = $false,
        [bool]$InstallSkill,
        [string]$Version = "",
        [scriptblock]$Log = { param($m) Write-Output $m }
    )

    $TargetDir = Assert-SafeInstallDir -TargetDir $TargetDir
    & $Log "[1/5] Preparing install directory: $TargetDir"

    # Preserve prior ownership metadata across repairs/upgrades
    $manifestPath = Join-Path $TargetDir "install_manifest.json"
    $prevProvisionedChild = $false
    $prevInstallSkill = $false
    $managedClientsSet = New-Object System.Collections.Generic.HashSet[string]([StringComparer]::OrdinalIgnoreCase)
    if (Test-Path -LiteralPath $manifestPath) {
        try {
            $prevManifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($prevManifest.PSObject.Properties.Name -contains 'provisionedChildSession') {
                $prevProvisionedChild = [bool]$prevManifest.provisionedChildSession
            }
            if ($prevManifest.PSObject.Properties.Name -contains 'installSkill') {
                $prevInstallSkill = [bool]$prevManifest.installSkill
            }
            if ($prevManifest.PSObject.Properties.Name -contains 'configuredClients') {
                foreach ($pc in @($prevManifest.configuredClients)) {
                    $pcs = [string]$pc
                    if (-not [string]::IsNullOrWhiteSpace($pcs)) { [void]$managedClientsSet.Add($pcs) }
                }
            }
        } catch {}
    }

    $ownedEntries = New-Object System.Collections.Generic.List[string]
    if ($Layout.BundledPythonDir) {
        # Order "runtime" BEFORE "app" so uninstall fails fast on locked python.exe before removing installer_cli.py
        $ownedEntries.Add("runtime")
    }
    foreach ($e in @("app", "Install-HybridComputerUse.ps1", "Uninstall-HybridComputerUse.ps1", "Uninstall.cmd", "Doctor.cmd", "install_manifest.json")) {
        $ownedEntries.Add($e)
    }
    if ($Layout.BundleManifestFile -and (Test-Path -LiteralPath $Layout.BundleManifestFile)) {
        $ownedEntries.Add("bundle_manifest.json")
    }

    $effectiveProvisionedChild = $prevProvisionedChild
    $effectiveInstallSkill = $prevInstallSkill
    $writeManifest = {
        $clientsArr = New-Object System.Collections.Generic.List[string]
        foreach ($c in $managedClientsSet) { $clientsArr.Add($c) }
        $manifestObj = [ordered]@{
            schemaVersion = 1
            product = "HybridComputerUse"
            version = $Version
            installDir = $TargetDir
            installedAtUtc = (Get-Date).ToUniversalTime().ToString("o")
            mode = $Layout.Mode
            ownedEntries = [string[]]@($ownedEntries)
            adminCleanupPath = "C:\ProgramData\AgyComputerAdmin\cleanup_agent_env.ps1"
            provisionedChildSession = [bool]$effectiveProvisionedChild
            configuredClients = [string[]]@($clientsArr)
            installSkill = [bool]$effectiveInstallSkill
        }
        $manifestJson = $manifestObj | ConvertTo-Json -Depth 4
        [System.IO.File]::WriteAllText($manifestPath, $manifestJson + "`n", $utf8NoBom)
    }

    New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
    # Write ownership manifest immediately so retries succeed cleanly even if an earlier build/step fails
    & $writeManifest

    $appRoot = Join-Path $TargetDir "app"
    New-Item -ItemType Directory -Path $appRoot -Force | Out-Null

    Copy-DirectoryClean -Source $Layout.SrcDir -Destination (Join-Path $appRoot "src")
    Copy-DirectoryClean -Source $Layout.NativeDir -Destination (Join-Path $appRoot "native")
    Copy-DirectoryClean -Source $Layout.ScriptsDir -Destination (Join-Path $appRoot "scripts")
    Copy-FileIfDistinct -Source $Layout.SkillFile -Destination (Join-Path $appRoot "SKILL.md")
    Copy-FileIfDistinct -Source $Layout.LicenseFile -Destination (Join-Path $appRoot "LICENSE")

    # Copy installer/uninstaller scripts and bundle_manifest.json into TargetDir so installed repair & Child Session upgrade work cleanly
    foreach ($f in @("Install-HybridComputerUse.ps1", "Uninstall-HybridComputerUse.ps1", "Uninstall.cmd")) {
        $srcF = Join-Path $PSScriptRoot $f
        Copy-FileIfDistinct -Source $srcF -Destination (Join-Path $TargetDir $f)
    }
    if ($Layout.BundleManifestFile -and (Test-Path -LiteralPath $Layout.BundleManifestFile)) {
        Copy-FileIfDistinct -Source $Layout.BundleManifestFile -Destination (Join-Path $TargetDir "bundle_manifest.json")
    }

    $pythonExe = ""
    if ($Layout.BundledPythonDir) {
        $rtDst = Join-Path $TargetDir "runtime\python"
        & $Log "[2/5] Deploying bundled official Python Embeddable runtime..."
        Copy-DirectoryClean -Source $Layout.BundledPythonDir -Destination $rtDst
        Configure-EmbeddedPth -PythonDir $rtDst
        $pythonExe = Join-Path $rtDst "python.exe"
    } else {
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $pyCmd) { throw "Python 3.11+ not found on PATH and no bundled runtime present." }
        $pythonExe = $pyCmd.Source
        Assert-SystemPythonVersion -PythonExe $pythonExe
        & $Log "[2/5] Using system Python runtime: $pythonExe"
    }

    & $Log "[3/5] Compiling 5 native x64 helpers locally via Windows csc.exe..."
    $buildScript = Join-Path $appRoot "native\build.ps1"
    $buildOut = & powershell -NoProfile -ExecutionPolicy Bypass -File $buildScript 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Native build failed:`n$($buildOut -join "`n")"
    }
    $binDir = Join-Path $appRoot "bin"
    if (-not (Test-Path -LiteralPath (Join-Path $binDir "AgySandboxRunner.exe"))) {
        throw "Expected native binaries missing in $binDir after build."
    }

    $srcPath = if ($Layout.BundledPythonDir) { "" } else { (Join-Path $appRoot "src") }

    # Create convenient Doctor.cmd shortcut inside TargetDir (escaping % for cmd.exe)
    $escPy = Escape-CmdLiteral $pythonExe
    $escBin = Escape-CmdLiteral $binDir
    if ($srcPath) {
        $escSrc = Escape-CmdLiteral $srcPath
        $doctorCmd = @"
@echo off
chcp 65001 >nul
set "PYTHONPATH=$escSrc"
"$escPy" -m agy_computer.installer_cli doctor --python-exe "$escPy" --bin-dir "$escBin" --pythonpath "$escSrc" --check-sandbox %*
pause
"@
    } else {
        $doctorCmd = @"
@echo off
chcp 65001 >nul
"$escPy" -m agy_computer.installer_cli doctor --python-exe "$escPy" --bin-dir "$escBin" --check-sandbox %*
pause
"@
    }
    [System.IO.File]::WriteAllText((Join-Path $TargetDir "Doctor.cmd"), $doctorCmd, $utf8NoBom)

    if ($SetupChildSession) {
        & $Log "[4/5] Provisioning least-privilege Child Session environment (AgyDesktopAgent)..."
        $setupScript = Join-Path $appRoot "scripts\setup_agent_env.ps1"
        $cleanupScript = Join-Path $appRoot "scripts\cleanup_agent_env.ps1"
        $agentExe = Join-Path $binDir "AgySessionAgent.exe"
        $effLocal = if ($LocalAppDataDir) { $LocalAppDataDir } else { $env:LOCALAPPDATA }
        Invoke-ElevatedChildSessionSetup `
            -Layout $Layout `
            -SetupScript $setupScript `
            -CleanupScript $cleanupScript `
            -AgentExe $agentExe `
            -EffectiveLocalAppData $effLocal `
            -UseMinimalShell $UseMinimalShell `
            -Log $Log
        $effectiveProvisionedChild = $true
        & $writeManifest
    } else {
        & $Log "[4/5] Skipping Child Session setup (sandbox & hidden_desktop ready without admin)."
    }

    & $Log "[5/5] Auto-configuring AI MCP clients ($SelectedClients) & running Doctor..."
    $cfgArgs = @(
        "configure",
        "--python-exe", $pythonExe,
        "--bin-dir", $binDir,
        "--clients", $SelectedClients,
        "--backend", $SelectedBackend,
        "--skill-src", (Join-Path $appRoot "SKILL.md"),
        "--json"
    )
    if ($srcPath) { $cfgArgs += @("--pythonpath", $srcPath) }
    if ($InstallSkill) { $cfgArgs += "--install-skill" } else { $cfgArgs += "--no-install-skill" }
    $cfgArgs += (Get-OverrideArgs)

    $cfgRes = Invoke-InstallerCli -PythonExe $pythonExe -SrcPath $srcPath -CliArgs $cfgArgs
    if ($cfgRes.ExitCode -ne 0) {
        throw "Client configuration failed:`n$($cfgRes.Output)"
    }
    $cfgJson = $cfgRes.Output | ConvertFrom-Json
    $anySkillInstalled = $false
    foreach ($entry in $cfgJson.configured) {
        & $Log ("      Configured {0}: {1} (skill={2})" -f $entry.client, $entry.configPath, $entry.skillInstalled)
        if ($entry.client) { [void]$managedClientsSet.Add([string]$entry.client) }
        if ($entry.skillInstalled) { $anySkillInstalled = $true }
    }
    if (-not $cfgJson.configured -or $cfgJson.configured.Count -eq 0) {
        & $Log "      Note: 0 AI clients configured (either none selected or none detected)."
    }
    if ($InstallSkill -and $anySkillInstalled) {
        $effectiveInstallSkill = $true
    }
    & $writeManifest

    # Register per-user Add/Remove Programs uninstall entry (only in real non-overridden installs)
    if (-not $HomeDir -and -not $LocalAppDataDir) {
        try {
            $uninstKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\HybridComputerUse"
            New-Item -Path $uninstKey -Force | Out-Null
            Set-ItemProperty -Path $uninstKey -Name "DisplayName" -Value "Hybrid Computer Use (MCP Server)"
            Set-ItemProperty -Path $uninstKey -Name "Publisher" -Value "HLenu"
            Set-ItemProperty -Path $uninstKey -Name "InstallLocation" -Value $TargetDir
            Set-ItemProperty -Path $uninstKey -Name "UninstallString" -Value "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$TargetDir\Uninstall-HybridComputerUse.ps1`""
            Set-ItemProperty -Path $uninstKey -Name "NoModify" -Value 1 -Type DWord
            Set-ItemProperty -Path $uninstKey -Name "NoRepair" -Value 1 -Type DWord
        } catch {}
    }

    # Run Doctor health check from an unrelated working directory so saved runtime/PYTHONPATH is truly verified
    $docArgs = @("doctor", "--python-exe", $pythonExe, "--bin-dir", $binDir, "--json")
    if ($srcPath) { $docArgs += @("--pythonpath", $srcPath) }
    if (-not $SkipSandboxCheck.IsPresent) { $docArgs += "--check-sandbox" }
    if ($SetupChildSession) { $docArgs += "--check-child-session" }
    Push-Location $env:TEMP
    try {
        $docRes = Invoke-InstallerCli -PythonExe $pythonExe -SrcPath $srcPath -CliArgs $docArgs
    } finally {
        Pop-Location
    }
    if ($docRes.ExitCode -ne 0) {
        throw "Doctor verification failed:`n$($docRes.Output)"
    }
    $docJson = $docRes.Output | ConvertFrom-Json
    & $Log ("Doctor PASS (v{0}): binaries={1}, mcp_stdio={2} ({3} tools)" -f $docJson.version, $docJson.checks.binaries.ok, $docJson.checks.mcp_stdio.ok, $docJson.checks.mcp_stdio.toolCount)

    return @{
        InstallDir = $TargetDir
        PythonExe = $pythonExe
        BinDir = $binDir
        Configure = $cfgJson
        Doctor = $docJson
    }
}

$layout = Resolve-SourceLayout -ScriptDir $PSScriptRoot
$effLocalAppData = if ($LocalAppDataDir) { $LocalAppDataDir } else { $env:LOCALAPPDATA }
if (-not $InstallDir) {
    $InstallDir = Join-Path $effLocalAppData "HybridComputerUse"
}

# Pre-flight detect using bundled python (if present) or validated system python 3.11+
if ($layout.BundledPythonDir) {
    $probePy = Join-Path $layout.BundledPythonDir "python.exe"
} else {
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pyCmd) { throw "Python 3.11+ not found on PATH and no bundled runtime present." }
    $probePy = $pyCmd.Source
    Assert-SystemPythonVersion -PythonExe $probePy
}
$detectRes = Invoke-InstallerCli -PythonExe $probePy -SrcPath $layout.SrcDir -CliArgs (@("detect", "--json") + (Get-OverrideArgs))
if ($detectRes.ExitCode -ne 0) {
    throw "Pre-flight detect failed:`n$($detectRes.Output)"
}
$detectData = $detectRes.Output | ConvertFrom-Json

if ($Silent) {
    $doChild = $EnableChildSession.IsPresent -and (-not $SkipChildSession.IsPresent)
    $res = Invoke-CoreInstall `
        -Layout $layout `
        -TargetDir $InstallDir `
        -SelectedClients $Clients `
        -SelectedBackend $Backend `
        -SetupChildSession $doChild `
        -UseMinimalShell ($doChild -and $MinimalShell.IsPresent) `
        -InstallSkill (-not $NoSkill.IsPresent) `
        -Version ([string]$detectData.version)
    Write-Output ""
    Write-Output "Installation complete! Restart your AI client to start using agy-windows-computer."
    exit 0
}

# --- Lightweight Native WinForms Wizard UI (zero extra dependencies) ---
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$script:installExitCode = 0

$form = New-Object System.Windows.Forms.Form
$form.Text = "Hybrid Computer Use v$($detectData.version) — 一键安装向导"
$form.Size = New-Object System.Drawing.Size(600, 586)
$form.StartPosition = "CenterScreen"
$form.FormBorderStyle = "FixedDialog"
$form.MaximizeBox = $false
$form.Font = New-Object System.Drawing.Font("Segoe UI", 9.5)

$titleLbl = New-Object System.Windows.Forms.Label
$titleLbl.Text = "Hybrid Computer Use — 给你的 AI 一台独立的 Windows 电脑"
$titleLbl.Font = New-Object System.Drawing.Font("Segoe UI", 12, [System.Drawing.FontStyle]::Bold)
$titleLbl.Location = New-Object System.Drawing.Point(20, 16)
$titleLbl.AutoSize = $true
$form.Controls.Add($titleLbl)

$editionText = "{0} ({1}) | 独立桌面支持: {2}" -f $detectData.windowsEdition.productName, $detectData.windowsEdition.editionId, $(if ($detectData.childSessionSupported) { "支持 (Pro/Enterprise/LTSC)" } else { "仅沙盒/隐藏桌面 (Windows Home)" })
$envLbl = New-Object System.Windows.Forms.Label
$envLbl.Text = "环境检测: $editionText"
$envLbl.Location = New-Object System.Drawing.Point(20, 48)
$envLbl.Size = New-Object System.Drawing.Size(540, 22)
$envLbl.ForeColor = [System.Drawing.Color]::FromArgb(40, 90, 160)
$form.Controls.Add($envLbl)

$dirLbl = New-Object System.Windows.Forms.Label
$dirLbl.Text = "安装目录:"
$dirLbl.Location = New-Object System.Drawing.Point(20, 80)
$dirLbl.AutoSize = $true
$form.Controls.Add($dirLbl)

$dirBox = New-Object System.Windows.Forms.TextBox
$dirBox.Text = $InstallDir
$dirBox.Location = New-Object System.Drawing.Point(95, 77)
$dirBox.Size = New-Object System.Drawing.Size(465, 24)
$form.Controls.Add($dirBox)

$chkChild = New-Object System.Windows.Forms.CheckBox
$chkChild.Text = "启用完整独立桌面 (child_session，需一次性管理员授权创建标准用户 AgyDesktopAgent)"
$chkChild.Location = New-Object System.Drawing.Point(20, 114)
$chkChild.Size = New-Object System.Drawing.Size(545, 24)
$chkChild.Enabled = [bool]$detectData.childSessionSupported
$chkChild.Checked = [bool]$detectData.childSessionSupported -and (-not $SkipChildSession.IsPresent)
$form.Controls.Add($chkChild)

$chkMinimalShell = New-Object System.Windows.Forms.CheckBox
$chkMinimalShell.Text = "精简无 Explorer 桌面模式 (可选，省约 450MB 内存与 80% 显存；修改系统级 IniFileMapping 为 USR:)"
$chkMinimalShell.Location = New-Object System.Drawing.Point(38, 140)
$chkMinimalShell.Size = New-Object System.Drawing.Size(527, 24)
$chkMinimalShell.Enabled = $chkChild.Checked
$chkMinimalShell.Checked = $chkChild.Checked -and $MinimalShell.IsPresent
$form.Controls.Add($chkMinimalShell)
$chkChild.Add_CheckedChanged({
    $chkMinimalShell.Enabled = $chkChild.Checked
    if (-not $chkChild.Checked) { $chkMinimalShell.Checked = $false }
})

$chkSkill = New-Object System.Windows.Forms.CheckBox
$chkSkill.Text = "自动安装 Agent Skill (SKILL.md，让 AI 自动选择最佳隔离后端)"
$chkSkill.Location = New-Object System.Drawing.Point(20, 168)
$chkSkill.Size = New-Object System.Drawing.Size(545, 24)
$chkSkill.Checked = -not $NoSkill.IsPresent
$form.Controls.Add($chkSkill)

$grpClients = New-Object System.Windows.Forms.GroupBox
$grpClients.Text = "自动接入已安装的 AI 客户端 (自动备份原配置，绝不覆盖其他 MCP)"
$grpClients.Location = New-Object System.Drawing.Point(20, 200)
$grpClients.Size = New-Object System.Drawing.Size(540, 130)
$form.Controls.Add($grpClients)

$clientNames = [ordered]@{
    antigravity    = "Antigravity (agy)"
    claude_desktop = "Claude Desktop"
    cursor         = "Cursor"
    codex          = "Codex CLI"
    claude_code    = "Claude Code"
}
$clientChecks = @{}
$idx = 0
foreach ($cid in $clientNames.Keys) {
    $info = $detectData.clients.$cid
    $cb = New-Object System.Windows.Forms.CheckBox
    $tag = if ($info.installed) { " [已检测到]" } else { " [未检测到]" }
    $cb.Text = $clientNames[$cid] + $tag
    $col = $idx % 2
    $row = [math]::Floor($idx / 2)
    $cb.Location = New-Object System.Drawing.Point((16 + $col * 260), (26 + $row * 30))
    $cb.Size = New-Object System.Drawing.Size(250, 24)
    $cb.Checked = [bool]$info.installed
    $grpClients.Controls.Add($cb)
    $clientChecks[$cid] = $cb
    $idx++
}

$logBox = New-Object System.Windows.Forms.TextBox
$logBox.Multiline = $true
$logBox.ReadOnly = $true
$logBox.ScrollBars = "Vertical"
$logBox.Location = New-Object System.Drawing.Point(20, 342)
$logBox.Size = New-Object System.Drawing.Size(540, 145)
$logBox.Font = New-Object System.Drawing.Font("Consolas", 8.5)
$logBox.Text = "准备就绪。点击 [一键安装并体检] 开始部署...`r`n"
$form.Controls.Add($logBox)

$btnInstall = New-Object System.Windows.Forms.Button
$btnInstall.Text = "一键安装并体检"
$btnInstall.Location = New-Object System.Drawing.Point(320, 498)
$btnInstall.Size = New-Object System.Drawing.Size(140, 34)
$btnInstall.BackColor = [System.Drawing.Color]::FromArgb(37, 99, 235)
$btnInstall.ForeColor = [System.Drawing.Color]::White
$btnInstall.FlatStyle = "Flat"
$form.Controls.Add($btnInstall)

$btnClose = New-Object System.Windows.Forms.Button
$btnClose.Text = "关闭"
$btnClose.Location = New-Object System.Drawing.Point(470, 498)
$btnClose.Size = New-Object System.Drawing.Size(90, 34)
$btnClose.Add_Click({ $form.Close() })
$form.Controls.Add($btnClose)

$btnInstall.Add_Click({
    $btnInstall.Enabled = $false
    $script:installExitCode = 1
    $logBox.Clear()
    $appendLog = {
        param($m)
        $logBox.AppendText("$m`r`n")
        [System.Windows.Forms.Application]::DoEvents()
    }
    try {
        $chosen = @($clientChecks.Keys | Where-Object { $clientChecks[$_].Checked })
        $clientsArg = if ($chosen.Count -gt 0) { $chosen -join "," } else { "none" }
        $targetBackend = if ($chkChild.Checked) { "auto" } else { "sandbox" }
        Invoke-CoreInstall `
            -Layout $layout `
            -TargetDir $dirBox.Text.Trim() `
            -SelectedClients $clientsArg `
            -SelectedBackend $targetBackend `
            -SetupChildSession $chkChild.Checked `
            -UseMinimalShell ($chkChild.Checked -and $chkMinimalShell.Checked) `
            -InstallSkill $chkSkill.Checked `
            -Version ([string]$detectData.version) `
            -Log $appendLog | Out-Null

        $script:installExitCode = 0
        & $appendLog ""
        & $appendLog "=== 安装与体检全部通过！ ==="
        & $appendLog "请重启你的 AI 客户端，直接对 AI 说："
        & $appendLog "  [用隔离电脑打开记事本写一段话] 或 [在沙盒里运行这个脚本]。"
        [System.Windows.Forms.MessageBox]::Show(
            "安装与体检全部通过！`n`n请重启你的 AI 客户端（Antigravity / Claude / Cursor / Codex）即可开箱使用。",
            "Hybrid Computer Use 安装完成",
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Information
        ) | Out-Null
    } catch {
        $script:installExitCode = 1
        & $appendLog ("ERROR: " + $_.Exception.Message)
        [System.Windows.Forms.MessageBox]::Show(
            "安装过程中出现错误：`n$($_.Exception.Message)",
            "安装失败",
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Error
        ) | Out-Null
        $btnInstall.Enabled = $true
    }
})

[void]$form.ShowDialog()
exit $script:installExitCode
