<#
.SYNOPSIS
Cleanly reverts all changes made by scripts\setup_agent_env.ps1.
Leaves host settings (fDenyTSConnections, LimitBlankPasswordUse, Administrator password) untouched.
#>
param(
    [string]$Username = "AgyDesktopAgent",
    [string]$TaskName = "AgyComputer_AgentAutoStart",
    [string]$SharedRoot = "C:\ProgramData\AgyComputer",
    [string]$AdminRoot = "C:\ProgramData\AgyComputerAdmin",
    [string]$HostLocalAppData = "",
    [switch]$DisableChildSessions
)

$ErrorActionPreference = "Continue"
$hadErrors = $false

function Get-ExactQwinstaSessionIds {
    param([string]$TargetUser)
    $ids = @()
    $rawLines = qwinsta 2>$null
    foreach ($line in $rawLines) {
        $text = $line.ToString().Trim()
        if (-not $text) { continue }
        $parts = $text -split '\s+'
        for ($i = 1; $i -lt $parts.Length; $i++) {
            if ($parts[$i] -match '^\d+$') {
                $sid = [int]$parts[$i]
                $userTok = $parts[$i - 1]
                if ($sid -gt 1 -and $sid -lt 65000 -and ($userTok -ieq $TargetUser)) {
                    $ids += $sid
                }
                break
            }
        }
    }
    return $ids
}

# Capture user SID before deletion so we can cleanly remove Win32_UserProfile afterwards
$existingUser = Get-LocalUser -Name $Username -ErrorAction SilentlyContinue
$targetSid = if ($existingUser) { $existingUser.SID.Value } else { $null }

# 1. Stop any resident AgyChildSessionHost and log off any active/disconnected session matching $Username EXACTLY
Get-Process -Name "AgyChildSessionHost" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 300
$sids = @(Get-ExactQwinstaSessionIds -TargetUser $Username)
foreach ($sid in $sids) {
    Write-Output "Logging off session $sid ($Username)..."
    logoff $sid
}

# Wait up to 20s for session logoff + profile hive unload (accommodates 360tray 10-15s logoff delay)
if ($sids.Count -gt 0 -or $targetSid) {
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        $remSids = @(Get-ExactQwinstaSessionIds -TargetUser $Username)
        $profLoaded = $false
        if ($targetSid) {
            $p = Get-CimInstance Win32_UserProfile -Filter "SID='$targetSid'" -ErrorAction SilentlyContinue
            if ($p -and $p.Loaded) { $profLoaded = $true }
        }
        if ($remSids.Count -eq 0 -and -not $profLoaded) { break }
        Start-Sleep -Milliseconds 500
    }
}

# 1b. Restore HKLM IniFileMapping\system.ini\boot\Shell if -MinimalShell was enabled
$minShellStateFile = ""
foreach ($cand in @((Join-Path $AdminRoot "minimal_shell_state.json"), (Join-Path $SharedRoot "admin\minimal_shell_state.json"))) {
    if (Test-Path -LiteralPath $cand) {
        $minShellStateFile = $cand
        break
    }
}
$minShellRestoreFailed = $false
if ($minShellStateFile) {
    try {
        $minState = Get-Content -LiteralPath $minShellStateFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $origIni = if ($minState.origIniFileMappingShell) { [string]$minState.origIniFileMappingShell } else { "SYS:Microsoft\Windows NT\CurrentVersion\Winlogon" }
        Set-ItemProperty -LiteralPath "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\IniFileMapping\system.ini\boot" -Name "Shell" -Value $origIni -ErrorAction Stop
        Write-Output "Restored HKLM IniFileMapping Shell -> '$origIni'."
    } catch {
        Write-Error "Failed to restore MinimalShell IniFileMapping registry value: $_"
        $minShellRestoreFailed = $true
        $hadErrors = $true
    }
}

# 2. Unregister non-SYSTEM At-Logon task
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    try {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
        Write-Output "Removed scheduled task '$TaskName'."
    } catch {
        Write-Error "Failed to unregister scheduled task '$TaskName': $_"
        $hadErrors = $true
    }
}

# 3. Remove local standard user + unloaded Win32_UserProfile (prevent orphan Profile leaks!)
if ($existingUser) {
    try {
        Remove-LocalUser -Name $Username -ErrorAction Stop
        Write-Output "Removed local user '$Username'."
    } catch {
        Write-Error "Failed to remove local user '$Username': $_"
        $hadErrors = $true
    }
}
if ($targetSid) {
    $prof = Get-CimInstance Win32_UserProfile -Filter "SID='$targetSid'" -ErrorAction SilentlyContinue
    if ($prof) {
        if (-not $prof.Loaded) {
            Remove-CimInstance -InputObject $prof -ErrorAction SilentlyContinue
            Write-Output "Removed unloaded user profile '$($prof.LocalPath)' ($targetSid)."
        } else {
            Write-Warning "Skipping Win32_UserProfile removal for '$($prof.LocalPath)' ($targetSid): hive still Loaded=True."
        }
    }
}

# 4. Remove DPAPI credential, shared directory, and any temporary child-state files
$credRoots = @($env:LOCALAPPDATA)
if ($HostLocalAppData -and ($HostLocalAppData -ine $env:LOCALAPPDATA)) {
    $credRoots += $HostLocalAppData
}
foreach ($cr in $credRoots) {
    if (-not $cr) { continue }
    $credFile = Join-Path $cr "AgyComputer\agent_cred.dpapi"
    if (Test-Path -LiteralPath $credFile) {
        try {
            Remove-Item -LiteralPath $credFile -Force -ErrorAction Stop
        } catch {
            Write-Error "Failed to remove credential file '$credFile': $_"
            $hadErrors = $true
        }
    }
}
$preserveSharedForRetry = $minShellRestoreFailed -and $minShellStateFile -and $minShellStateFile.StartsWith($SharedRoot, [StringComparison]::OrdinalIgnoreCase)
if (Test-Path -LiteralPath $SharedRoot) {
    if ($preserveSharedForRetry) {
        Write-Warning "Preserved '$SharedRoot' so saved MinimalShell state can be retried."
    } else {
        try {
            Remove-Item -LiteralPath $SharedRoot -Recurse -Force -ErrorAction Stop
        } catch {
            Write-Error "Failed to remove '$SharedRoot': $_"
            $hadErrors = $true
        }
    }
}
if (Test-Path -LiteralPath $AdminRoot) {
    if ($hadErrors) {
        Write-Warning "Preserved '$AdminRoot' (protected cleanup helper / MinimalShell rollback state) so you can retry rollback."
    } else {
        try {
            $cwdNow = (Get-Location).Path
            if ($cwdNow -and $cwdNow.StartsWith($AdminRoot, [StringComparison]::OrdinalIgnoreCase)) {
                Set-Location -LiteralPath $env:TEMP
            }
            Remove-Item -LiteralPath $AdminRoot -Recurse -Force -ErrorAction Stop
        } catch {
            Write-Error "Failed to remove '$AdminRoot': $_"
            $hadErrors = $true
        }
    }
}
Get-ChildItem -Path $env:TEMP -Filter "agy_child_state_*" -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
Write-Output "Cleaned DPAPI credential, $SharedRoot, and temporary state files."

# 5. Optionally disable Child Sessions (off by default to avoid breaking other tools)
if ($DisableChildSessions) {
    Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
public static class WtsChildOff {
    [DllImport("wtsapi32.dll", SetLastError=true)] public static extern bool WTSEnableChildSessions(bool enable);
}
"@
    [WtsChildOff]::WTSEnableChildSessions($false) | Out-Null
    Write-Output "Disabled Child Sessions."
}

if ($hadErrors) {
    Write-Error "Rollback completed with errors."
    exit 1
}
Write-Output "Rollback complete."
exit 0
