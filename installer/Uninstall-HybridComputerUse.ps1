<#
.SYNOPSIS
Clean uninstaller for hybrid-computer-use (removes MCP config entries, SKILL.md, Child Session user/task, and manifest-owned files only).
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "",
    [switch]$SkipChildSession,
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
        "S-1-5-18",
        "S-1-5-32-544",
        "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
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

function Resolve-TargetInstallDir {
    param([string]$ExplicitDir, [string]$EffectiveLocalAppData)
    if (-not [string]::IsNullOrWhiteSpace($ExplicitDir)) {
        return $ExplicitDir
    }
    # Only treat $PSScriptRoot as an installed copy if install_manifest.json exists right beside this script
    if (Test-Path -LiteralPath (Join-Path $PSScriptRoot "install_manifest.json")) {
        return $PSScriptRoot
    }
    if (-not $HomeDir -and -not $LocalAppDataDir) {
        $regPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\HybridComputerUse"
        if (Test-Path -LiteralPath $regPath) {
            $regLoc = (Get-ItemProperty -LiteralPath $regPath -Name "InstallLocation" -ErrorAction SilentlyContinue).InstallLocation
            if ($regLoc -and (Test-Path -LiteralPath (Join-Path $regLoc "install_manifest.json"))) {
                return $regLoc
            }
        }
    }
    return (Join-Path $EffectiveLocalAppData "HybridComputerUse")
}

try {
    $effLocalAppData = if ($LocalAppDataDir) { $LocalAppDataDir } else { $env:LOCALAPPDATA }
    $InstallDir = Resolve-TargetInstallDir -ExplicitDir $InstallDir -EffectiveLocalAppData $effLocalAppData
    if (-not (Test-Path -LiteralPath $InstallDir)) {
        throw "Install directory not found: $InstallDir"
    }
    $resolvedInst = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd('\')
    $manifestPath = Join-Path $resolvedInst "install_manifest.json"
    if (-not (Test-Path -LiteralPath $manifestPath)) {
        throw "Refusing to uninstall '$resolvedInst': install_manifest.json is missing. To protect unrelated files (or a downloaded zip bundle), only verified installations can be uninstalled."
    }

    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.product -ne "HybridComputerUse") {
        throw "Invalid install_manifest.json product value in '$resolvedInst'."
    }
    $manifestDir = [System.IO.Path]::GetFullPath([string]$manifest.installDir).TrimEnd('\')
    if ($manifestDir -ine $resolvedInst) {
        throw "install_manifest.json installDir ('$manifestDir') does not match target '$resolvedInst'; aborting to avoid deleting moved/unrelated files."
    }

    $ownedEntries = New-Object System.Collections.Generic.List[string]
    foreach ($entry in @($manifest.ownedEntries)) {
        $name = [string]$entry
        if ([string]::IsNullOrWhiteSpace($name) -or $name -match '[\\/:]' -or $name -eq '.' -or $name -eq '..') {
            throw "Invalid entry '$name' in install_manifest.json."
        }
        if (-not $ownedEntries.Contains($name)) {
            $ownedEntries.Add($name)
        }
    }
    if (-not $ownedEntries.Contains("install_manifest.json")) {
        $ownedEntries.Add("install_manifest.json")
    }

    if (-not $Silent) {
        Add-Type -AssemblyName System.Windows.Forms
        $ans = [System.Windows.Forms.MessageBox]::Show(
            "确定要完整卸载 Hybrid Computer Use 吗？`n`n将移除：`n- 各 AI 客户端中的 agy-windows-computer MCP 配置（保留其他 MCP）`n- 已安装的 SKILL.md`n- AgyDesktopAgent 用户/计划任务（如已安装）`n- 安装目录中的受管文件: $resolvedInst",
            "卸载 Hybrid Computer Use",
            [System.Windows.Forms.MessageBoxButtons]::YesNo,
            [System.Windows.Forms.MessageBoxIcon]::Question
        )
        if ($ans -ne [System.Windows.Forms.DialogResult]::Yes) { exit 0 }
    }

    $appRoot = Join-Path $resolvedInst "app"
    $bundledPy = Join-Path $resolvedInst "runtime\python\python.exe"

    # Only unconfigure clients and skills that this installation actually configured (legacy manifests fall back to all)
    $hasClientsProp = $manifest.PSObject.Properties.Name -contains 'configuredClients'
    $clientsToClean = ""
    if ($hasClientsProp) {
        $cList = @($manifest.configuredClients | ForEach-Object { [string]$_ } | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
        if ($cList.Count -gt 0) {
            $clientsToClean = $cList -join ","
        }
    } else {
        $clientsToClean = "all"
    }
    $removeSkillFlag = if ($manifest.PSObject.Properties.Name -contains 'installSkill') {
        if ([bool]$manifest.installSkill) { "--remove-skill" } else { "--no-remove-skill" }
    } else {
        "--remove-skill"
    }

    if ($clientsToClean) {
        $pythonExe = if (Test-Path -LiteralPath $bundledPy) { $bundledPy } else { (Get-Command python -ErrorAction SilentlyContinue).Source }
        $cliPy = Join-Path $appRoot "src\agy_computer\installer_cli.py"
        if (-not $pythonExe -or (-not (Test-Path -LiteralPath $cliPy))) {
            throw "Cannot run installer_cli unconfigure (missing Python or installer_cli.py in '$resolvedInst')."
        }

        Write-Output "[1/3] Removing agy-windows-computer from AI client configs ($clientsToClean)..."
        $prevPyPath = $env:PYTHONPATH
        try {
            if (-not (Test-Path -LiteralPath $bundledPy)) { $env:PYTHONPATH = Join-Path $appRoot "src" }
            $uArgs = @("-m", "agy_computer.installer_cli", "unconfigure", "--clients", $clientsToClean, $removeSkillFlag)
            if ($HomeDir) { $uArgs += @("--home", $HomeDir) }
            if ($AppDataDir) { $uArgs += @("--appdata", $AppDataDir) }
            if ($LocalAppDataDir) { $uArgs += @("--localappdata", $LocalAppDataDir) }
            & $pythonExe @uArgs
            $unconfigCode = $LASTEXITCODE
        } finally {
            if ($null -eq $prevPyPath) { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue }
            else { $env:PYTHONPATH = $prevPyPath }
        }
        if ($unconfigCode -ne 0) {
            throw "Client config cleanup failed (exit code $unconfigCode). Installation was preserved so you can inspect the malformed config and retry."
        }
    } else {
        Write-Output "[1/3] No AI clients were configured by this installation; skipped."
    }

    $hasProvProp = $manifest.PSObject.Properties.Name -contains 'provisionedChildSession'
    if ($SkipChildSession) {
        Write-Output "[2/3] Skipped Child Session cleanup."
    } elseif ($hasProvProp -and (-not [bool]$manifest.provisionedChildSession)) {
        Write-Output "[2/3] This installation did not provision Child Session; skipped."
    } else {
        $hasAgentUser = $null -ne (Get-LocalUser -Name "AgyDesktopAgent" -ErrorAction SilentlyContinue)
        $hasTask = $null -ne (Get-ScheduledTask -TaskName "AgyComputer_AgentAutoStart" -ErrorAction SilentlyContinue)
        $hasAdminDir = Test-Path -LiteralPath "C:\ProgramData\AgyComputerAdmin"
        if ($hasAgentUser -or $hasTask -or $hasAdminDir) {
            Write-Output "[2/3] Cleaning up AgyDesktopAgent environment..."
            $adminCleanup = if ($manifest.adminCleanupPath) { [string]$manifest.adminCleanupPath } else { "C:\ProgramData\AgyComputerAdmin\cleanup_agent_env.ps1" }
            $localCleanup = Join-Path $appRoot "scripts\cleanup_agent_env.ps1"
            if (Test-IsAdmin) {
                $scriptToRun = if (Test-Path -LiteralPath $adminCleanup) { $adminCleanup } elseif (Test-Path -LiteralPath $localCleanup) { $localCleanup } else { "" }
                if (-not $scriptToRun) {
                    throw "Child Session environment exists but cleanup_agent_env.ps1 was not found."
                }
                & powershell -NoProfile -ExecutionPolicy Bypass -File $scriptToRun -HostLocalAppData $effLocalAppData
                if ($LASTEXITCODE -ne 0) {
                    throw "cleanup_agent_env.ps1 failed with exit code $LASTEXITCODE. Installation preserved for retry."
                }
            } else {
                if (-not (Test-Path -LiteralPath $adminCleanup) -or (-not (Test-AdminProtectedFile -Path $adminCleanup))) {
                    throw "Refusing to elevate user-writable cleanup script; Admin-protected helper '$adminCleanup' is missing or untrusted. Run cleanup_agent_env.ps1 from an Administrator PowerShell or retry with -SkipChildSession."
                }
                $proc = Start-Process -FilePath "powershell.exe" `
                    -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$adminCleanup`"", "-HostLocalAppData", "`"$effLocalAppData`"") `
                    -Verb RunAs -Wait -PassThru
                if ($proc.ExitCode -ne 0) {
                    throw "Elevated cleanup_agent_env.ps1 failed with exit code $($proc.ExitCode). Installation preserved for retry."
                }
            }
            $userCred = Join-Path $effLocalAppData "AgyComputer\agent_cred.dpapi"
            if (Test-Path -LiteralPath $userCred) {
                Remove-Item -LiteralPath $userCred -Force -ErrorAction SilentlyContinue
            }
        } else {
            Write-Output "[2/3] No Child Session environment detected; skipped."
        }
    }

    if (-not $HomeDir -and -not $LocalAppDataDir) {
        Remove-Item -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\HybridComputerUse" -Force -ErrorAction SilentlyContinue
    }

    Write-Output "[3/3] Removing manifest-owned files from: $resolvedInst"
    $resolvedSelf = [System.IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')
    $resolvedCwd = [System.IO.Path]::GetFullPath((Get-Location).Path).TrimEnd('\')
    $instPrefix = $resolvedInst + '\'
    $isSelfInside = (
        ($resolvedSelf -ieq $resolvedInst) -or $resolvedSelf.StartsWith($instPrefix, [StringComparison]::OrdinalIgnoreCase) -or
        ($resolvedCwd -ieq $resolvedInst) -or $resolvedCwd.StartsWith($instPrefix, [StringComparison]::OrdinalIgnoreCase)
    )

    # Always delete "runtime" BEFORE "app" so a running MCP client holding python.exe open fails fast while app\src\agy_computer\installer_cli.py remains intact for retry
    $orderedOwned = New-Object System.Collections.Generic.List[string]
    if ($ownedEntries.Contains("runtime")) { $orderedOwned.Add("runtime") }
    foreach ($entry in $ownedEntries) {
        if ($entry -ne "runtime") { $orderedOwned.Add($entry) }
    }

    $deferredNames = @("Uninstall-HybridComputerUse.ps1", "Uninstall.cmd", "install_manifest.json")
    if (-not $isSelfInside) {
        foreach ($entry in $orderedOwned) {
            $targetEntry = Join-Path $resolvedInst $entry
            if (Test-Path -LiteralPath $targetEntry) {
                try {
                    Remove-Item -LiteralPath $targetEntry -Recurse -Force -ErrorAction Stop
                } catch {
                    if ($entry -eq "runtime") {
                        throw "Failed to remove '$targetEntry' (an AI MCP client may still be holding python.exe open). Close your AI client and re-run Uninstall."
                    }
                    throw
                }
            }
        }
        $remaining = @(Get-ChildItem -LiteralPath $resolvedInst -Force -ErrorAction SilentlyContinue)
        if ($remaining.Count -eq 0) {
            [System.IO.Directory]::Delete($resolvedInst, $false)
            if (Test-Path -LiteralPath $resolvedInst) {
                throw "Failed to delete empty install directory '$resolvedInst'."
            }
        } else {
            Write-Output "Preserved $($remaining.Count) unowned item(s) inside '$resolvedInst'."
        }
    } else {
        # Remove all non-self owned entries synchronously first (with "runtime" before "app")
        $remainingOwned = New-Object System.Collections.Generic.List[string]
        foreach ($entry in $orderedOwned) {
            if ($deferredNames -contains $entry) {
                $remainingOwned.Add($entry)
                continue
            }
            $targetEntry = Join-Path $resolvedInst $entry
            if (Test-Path -LiteralPath $targetEntry) {
                try {
                    Remove-Item -LiteralPath $targetEntry -Recurse -Force -ErrorAction Stop
                } catch {
                    if ($entry -eq "runtime") {
                        throw "Failed to remove '$targetEntry' (an AI MCP client may still be holding python.exe open). Close your AI client and re-run Uninstall."
                    }
                    throw
                }
            }
        }

        # Spawn detached PowerShell from TEMP that waits for this PID, deletes remaining owned entries via -LiteralPath, and deletes $resolvedInst only if empty
        $payloadObj = @{
            parentPid = $PID
            installDir = $resolvedInst
            entries = @($remainingOwned)
        } | ConvertTo-Json -Compress
        $b64Payload = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($payloadObj))
        $helperScript = @"
`$cfg = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$b64Payload')) | ConvertFrom-Json
Wait-Process -Id ([int]`$cfg.parentPid) -ErrorAction SilentlyContinue
for (`$i = 0; `$i -lt 40; `$i++) {
    `$allGone = `$true
    foreach (`$name in @(`$cfg.entries)) {
        `$p = Join-Path `$cfg.installDir `$name
        if (Test-Path -LiteralPath `$p) {
            try { Remove-Item -LiteralPath `$p -Recurse -Force -ErrorAction Stop } catch { `$allGone = `$false }
        }
    }
    if (`$allGone) {
        if (Test-Path -LiteralPath `$cfg.installDir) {
            `$rem = @(Get-ChildItem -LiteralPath `$cfg.installDir -Force -ErrorAction SilentlyContinue)
            if (`$rem.Count -eq 0) {
                try { [System.IO.Directory]::Delete(`$cfg.installDir, `$false) } catch {}
            }
        }
        if (-not (Test-Path -LiteralPath `$cfg.installDir) -or (@(Get-ChildItem -LiteralPath `$cfg.installDir -Force -ErrorAction SilentlyContinue).Count -gt 0)) {
            break
        }
    }
    Start-Sleep -Milliseconds 250
}
"@
        $encHelper = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($helperScript))
        Start-Process -FilePath "powershell.exe" `
            -WorkingDirectory $env:TEMP `
            -ArgumentList @("-NoProfile", "-WindowStyle", "Hidden", "-EncodedCommand", $encHelper) `
            -WindowStyle Hidden | Out-Null
    }

    Write-Output "Uninstall complete!"
    if (-not $Silent) {
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show(
            "Hybrid Computer Use 已完整卸载。",
            "卸载完成",
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Information
        ) | Out-Null
    }
    exit 0
} catch {
    $errMsg = $_.Exception.Message
    Write-Error $errMsg
    if (-not $Silent) {
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show(
            "卸载失败（原安装已保留，可修复后重试）：`n$errMsg",
            "卸载失败",
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Error
        ) | Out-Null
    }
    exit 1
}
