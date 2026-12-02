<#
.SYNOPSIS
One-time, reversible setup for Antigravity Windows Virtual Desktop (AV/EDR-hardened).

What this script does ONCE (so runtime requires ZERO schtasks, ZERO SYSTEM, ZERO user creation, ZERO Admin rights):
1. Enables Windows Child Sessions once (persists in HKLM\SYSTEM\CurrentControlSet\Control\Terminal Server\fDenyChildConnections=0).
2. Creates a least-privilege Standard User (default: AgyDesktopAgent) in Users + Remote Desktop Users ONLY (NOT Administrators).
3. Stores the generated password encrypted with Windows DPAPI (CurrentUser scope) in %LOCALAPPDATA%\AgyComputer\agent_cred.dpapi.
4. Creates an ACL-scoped runtime + shared workspace folder at C:\ProgramData\AgyComputer (accessible only to current host user, AgyDesktopAgent, Administrators, SYSTEM).
5. Registers ONE non-SYSTEM At-Logon Scheduled Task running as AgyDesktopAgent (RunLevel=Limited, LogonType=Interactive) to start AgySessionAgent.exe in --watch mode.

Run scripts\cleanup_agent_env.ps1 at any time to cleanly revert all changes.
#>
param(
    [string]$Username = "AgyDesktopAgent",
    [string]$TaskName = "AgyComputer_AgentAutoStart",
    [string]$SharedRoot = "C:\ProgramData\AgyComputer",
    [string]$AdminRoot = "C:\ProgramData\AgyComputerAdmin",
    [string]$HostUserSid = "",
    [string]$AgentExePath = "",
    [string]$CleanupScriptSource = "",
    [string]$CredHandoffPath = "",
    [switch]$MinimalShell
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Security

$repoRoot = Split-Path -Parent $PSScriptRoot
$agentExe = if ($AgentExePath) { $AgentExePath } else { Join-Path $repoRoot "bin\AgySessionAgent.exe" }
if (-not (Test-Path -LiteralPath $agentExe)) {
    throw "Missing $agentExe. Run native\build.ps1 first."
}
$cleanupSrc = if ($CleanupScriptSource) { $CleanupScriptSource } else { Join-Path $PSScriptRoot "cleanup_agent_env.ps1" }

$currentIdentity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$currentSidObj = $currentIdentity.User
$hostSidObj = if ($HostUserSid) {
    New-Object System.Security.Principal.SecurityIdentifier($HostUserSid)
} else {
    $currentSidObj
}
$sameHostUser = ($hostSidObj.Value -ieq $currentSidObj.Value)

# 1. Enable Windows Child Sessions once
Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
public static class WtsChildHelper {
    [DllImport("wtsapi32.dll", SetLastError=true)] public static extern bool WTSIsChildSessionsEnabled(out bool enabled);
    [DllImport("wtsapi32.dll", SetLastError=true)] public static extern bool WTSEnableChildSessions(bool enable);
}
"@
[bool]$enabled = $false
if (-not ([WtsChildHelper]::WTSIsChildSessionsEnabled([ref]$enabled)) -or -not $enabled) {
    if (-not [WtsChildHelper]::WTSEnableChildSessions($true)) {
        throw "WTSEnableChildSessions(true) failed. Run setup_agent_env.ps1 once in an elevated terminal."
    }
}
Write-Output "[1/5] Windows Child Sessions enabled (fDenyChildConnections=0)."

# 2. Generate strong password and create/update least-privilege Standard User (NO Administrators!)
$rng = New-Object System.Security.Cryptography.RNGCryptoServiceProvider
$bytes = New-Object byte[] 18
$rng.GetBytes($bytes)
$rawPass = "Agy!" + [Convert]::ToBase64String($bytes).Replace('+','a').Replace('/','b').Replace('=','c') + "#9"
$secPass = ConvertTo-SecureString $rawPass -AsPlainText -Force

$existing = Get-LocalUser -Name $Username -ErrorAction SilentlyContinue
if ($existing) {
    Set-LocalUser -Name $Username -Password $secPass -PasswordNeverExpires $true -UserMayChangePassword $false
    # Ensure NOT in Administrators
    try { Remove-LocalGroupMember -Group "Administrators" -Member $Username -ErrorAction Stop } catch {}
} else {
    New-LocalUser -Name $Username -Password $secPass -FullName "Antigravity Desktop Agent" `
        -Description "Antigravity isolated desktop agent (non-Admin)" `
        -PasswordNeverExpires -UserMayNotChangePassword | Out-Null
}
try { Add-LocalGroupMember -Group "Users" -Member $Username -ErrorAction Stop } catch {}
try { Add-LocalGroupMember -Group "Remote Desktop Users" -Member $Username -ErrorAction Stop } catch {}
Write-Output "[2/5] Standard user '$Username' ready (groups: Users + Remote Desktop Users ONLY, non-Admin)."

# 3. Create ACL-hardened control-plane, sibling admin-protected helper, and workspace directories (purge stale ACEs on re-run!)
#    - SharedRoot: agent user gets Traverse/Read (This folder only, NO inheritance, NO write)
#    - sessions\ & sandbox\: host SID / SYSTEM / Admins ONLY (ZERO access for agent user!)
#    - AdminRoot (sibling C:\ProgramData\AgyComputerAdmin): SYSTEM / Admins FullControl, host SID ReadAndExecute ONLY (NO non-admin write/rename!)
#    - AdminRoot\bin\: SYSTEM / Admins FullControl, host SID + agent user ReadAndExecute ONLY
#    - workspace\: agent user gets Modify (OI)(CI)
$workspaceDir = Join-Path $SharedRoot "workspace"
$sessionsDir = Join-Path $SharedRoot "sessions"
$sandboxDir = Join-Path $SharedRoot "sandbox"
$adminDir = $AdminRoot
$adminBinDir = Join-Path $adminDir "bin"

foreach ($checkRp in @($SharedRoot, $adminDir, $adminBinDir)) {
    if (Test-Path -LiteralPath $checkRp) {
        $rpItem = Get-Item -LiteralPath $checkRp -Force
        if (($rpItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Refusing to operate on reparse point '$checkRp'."
        }
    }
}

New-Item -ItemType Directory -Path $SharedRoot -Force | Out-Null
New-Item -ItemType Directory -Path $workspaceDir -Force | Out-Null
New-Item -ItemType Directory -Path $sessionsDir -Force | Out-Null
New-Item -ItemType Directory -Path $sandboxDir -Force | Out-Null
New-Item -ItemType Directory -Path $adminDir -Force | Out-Null
New-Item -ItemType Directory -Path $adminBinDir -Force | Out-Null

$inherit = [System.Security.AccessControl.InheritanceFlags]"ContainerInherit,ObjectInherit"
$noInherit = [System.Security.AccessControl.InheritanceFlags]::None
$prop = [System.Security.AccessControl.PropagationFlags]::None
$allow = [System.Security.AccessControl.AccessControlType]::Allow
$systemSid = New-Object System.Security.Principal.SecurityIdentifier([System.Security.Principal.WellKnownSidType]::LocalSystemSid, $null)
$adminsSid = New-Object System.Security.Principal.SecurityIdentifier([System.Security.Principal.WellKnownSidType]::BuiltinAdministratorsSid, $null)

function Set-CleanDirAcl {
    param(
        [string]$Path,
        [System.Security.AccessControl.FileSystemAccessRule[]]$Rules
    )
    $sec = New-Object System.Security.AccessControl.DirectorySecurity
    $sec.SetOwner($adminsSid)
    $sec.SetAccessRuleProtection($true, $false)
    foreach ($r in $Rules) { $sec.AddAccessRule($r) }
    Set-Acl -LiteralPath $Path -AclObject $sec
}

$adminRules = @(
    (New-Object System.Security.AccessControl.FileSystemAccessRule($systemSid, "FullControl", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule($adminsSid, "FullControl", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule($hostSidObj, "FullControl", $inherit, $prop, $allow))
)

# SharedRoot: agent user can only traverse/read non-inherited root (cannot write/delete or inherit into sessions/sandbox)
$rootRules = $adminRules + @(
    (New-Object System.Security.AccessControl.FileSystemAccessRule("$env:COMPUTERNAME\$Username", "ReadAndExecute", $noInherit, $prop, $allow))
)
Set-CleanDirAcl -Path $SharedRoot -Rules $rootRules

# Control-plane metadata & AppContainer sandboxes: completely sealed from AgyDesktopAgent!
Set-CleanDirAcl -Path $sessionsDir -Rules $adminRules
Set-CleanDirAcl -Path $sandboxDir -Rules $adminRules

# Sibling Admin-protected elevation helper & scheduled-task binary directory (ZERO non-admin write/rename on dir OR ancestors!)
$adminOnlyDirRules = @(
    (New-Object System.Security.AccessControl.FileSystemAccessRule($systemSid, "FullControl", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule($adminsSid, "FullControl", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule($hostSidObj, "ReadAndExecute", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule("$env:COMPUTERNAME\$Username", "ReadAndExecute", $noInherit, $prop, $allow))
)
Set-CleanDirAcl -Path $adminDir -Rules $adminOnlyDirRules

$adminBinRules = @(
    (New-Object System.Security.AccessControl.FileSystemAccessRule($systemSid, "FullControl", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule($adminsSid, "FullControl", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule($hostSidObj, "ReadAndExecute", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule("$env:COMPUTERNAME\$Username", "ReadAndExecute", $inherit, $prop, $allow))
)
Set-CleanDirAcl -Path $adminBinDir -Rules $adminBinRules

# Workspace: agent user has Modify strictly under workspace\
$wsRules = $adminRules + @(
    (New-Object System.Security.AccessControl.FileSystemAccessRule("$env:COMPUTERNAME\$Username", "Modify", $inherit, $prop, $allow))
)
Set-CleanDirAcl -Path $workspaceDir -Rules $wsRules

# Stage Admin-protected copies of AgySessionAgent.exe, setup_agent_env.ps1, and cleanup_agent_env.ps1
$adminAgentExe = Join-Path $adminBinDir "AgySessionAgent.exe"
$srcAgentFull = [System.IO.Path]::GetFullPath($agentExe)
$dstAgentFull = [System.IO.Path]::GetFullPath($adminAgentExe)
if ($srcAgentFull -ine $dstAgentFull) {
    Copy-Item -LiteralPath $agentExe -Destination $adminAgentExe -Force
}
$adminSetupDst = Join-Path $adminDir "setup_agent_env.ps1"
$runningFromAdminDir = $PSCommandPath -and ([System.IO.Path]::GetFullPath($PSCommandPath) -ieq [System.IO.Path]::GetFullPath($adminSetupDst))
if ($PSCommandPath -and (-not $runningFromAdminDir)) {
    Copy-Item -LiteralPath $PSCommandPath -Destination $adminSetupDst -Force
}
$adminCleanupDst = Join-Path $adminDir "cleanup_agent_env.ps1"
if ($runningFromAdminDir -and (Test-Path -LiteralPath $adminCleanupDst)) {
    # Security: never allow an already-staged protected setup helper to overwrite the trusted cleanup helper from a caller-supplied path.
} elseif (Test-Path -LiteralPath $cleanupSrc) {
    if ([System.IO.Path]::GetFullPath($cleanupSrc) -ine [System.IO.Path]::GetFullPath($adminCleanupDst)) {
        Copy-Item -LiteralPath $cleanupSrc -Destination $adminCleanupDst -Force
    }
}
Write-Output "[3/5] ACL-hardened directories & admin-protected helpers ready (hostSID=$($hostSidObj.Value)) -> $SharedRoot & $adminDir"

# 4. Validate credential destination upfront (write happens only AFTER task & MinimalShell succeed so failures never leave plaintext on disk)
$payloadJson = (@{ username = $Username; password = $rawPass; sharedRoot = $SharedRoot; taskName = $TaskName } | ConvertTo-Json -Compress)
$plainBytes = [System.Text.Encoding]::UTF8.GetBytes($payloadJson)
$handoffFull = ""
if (-not $sameHostUser) {
    if (-not $CredHandoffPath) {
        throw "Alternate-admin UAC detected (elevated=$($currentSidObj.Value), host=$($hostSidObj.Value)), but -CredHandoffPath was not provided."
    }
    $sessionsPrefix = [System.IO.Path]::GetFullPath($sessionsDir).TrimEnd('\') + '\'
    $handoffFull = [System.IO.Path]::GetFullPath($CredHandoffPath)
    if (-not $handoffFull.StartsWith($sessionsPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "CredHandoffPath must reside inside ACL-sealed $sessionsDir."
    }
}

# 5. Register ONE non-SYSTEM At-Logon Scheduled Task running Admin-protected AgySessionAgent.exe as $Username (RunLevel=Limited)
$bootFile = Join-Path $SharedRoot "session_boot.json"
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
$action = New-ScheduledTaskAction -Execute $adminAgentExe -Argument "--watch `"$bootFile`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\$Username"
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$Username" -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 0) -MultipleInstances IgnoreNew
try {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force -ErrorAction Stop | Out-Null
} catch {
    throw "Failed to register scheduled task '$TaskName' for '$adminAgentExe' ($($_.Exception.Message)). If security software (e.g. 360) prompted to allow creating the task, click Allow and re-run setup."
}
Write-Output "[4/5] Non-SYSTEM At-Logon task '$TaskName' registered (Principal=$Username, RunLevel=Limited, Exe=$adminAgentExe)."

# Optional Track A: Per-user Minimal Shell (No-Explorer) for $Username via IniFileMapping USR:, cleanly reversible via cleanup_agent_env.ps1 or re-running without -MinimalShell
$minShellStateFile = Join-Path $adminDir "minimal_shell_state.json"
$legacyMinShellStateFile = Join-Path $SharedRoot "admin\minimal_shell_state.json"
$iniBootKey = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\IniFileMapping\system.ini\boot"
$agentUserObj = Get-LocalUser -Name $Username
$agentSid = $agentUserObj.SID.Value

function Invoke-EditAgentWinlogonShell {
    param([string]$TargetSid, [string]$NtUserDat, [string]$ShellValue, [switch]$Remove)
    $tmpHive = "HKU\AgyMinShell_$PID"
    $loadedTmp = $false
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if (Test-Path -LiteralPath "Registry::HKEY_USERS\$TargetSid") {
            $hiveRoot = "HKU\$TargetSid"
        } else {
            if (-not (Test-Path -LiteralPath $NtUserDat)) { return }
            $loadOut = & reg load $tmpHive $NtUserDat 2>&1
            if ($LASTEXITCODE -ne 0) {
                throw "Failed to load user hive '$NtUserDat': $($loadOut -join ' ')"
            }
            $hiveRoot = $tmpHive
            $loadedTmp = $true
        }
        try {
            $winlogonSub = "$hiveRoot\Software\Microsoft\Windows NT\CurrentVersion\Winlogon"
            if ($Remove) {
                $null = & reg delete $winlogonSub /v Shell /f 2>&1
            } else {
                $addOut = & reg add $winlogonSub /v Shell /t REG_SZ /d $ShellValue /f 2>&1
                if ($LASTEXITCODE -ne 0) {
                    throw "Failed to set per-user Winlogon\Shell: $($addOut -join ' ')"
                }
            }
        } finally {
            if ($loadedTmp) {
                [GC]::Collect()
                [GC]::WaitForPendingFinalizers()
                Start-Sleep -Milliseconds 150
                $null = & reg unload $tmpHive 2>&1
            }
        }
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

if ($MinimalShell) {
    $prof = Get-CimInstance Win32_UserProfile -Filter "SID='$agentSid'" -ErrorAction SilentlyContinue
    $profPath = if ($prof) { $prof.LocalPath } else { "" }
    if (-not $profPath -or (-not (Test-Path -LiteralPath (Join-Path $profPath "NTUSER.DAT")))) {
        Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
using System.Text;
public static class UserEnvProfileHelper {
    [DllImport("userenv.dll", CharSet = CharSet.Unicode)]
    public static extern int CreateProfile(string pszUserSid, string pszUserName, StringBuilder pszProfilePath, uint cchProfilePath);
}
"@
        $sb = New-Object System.Text.StringBuilder 260
        $hr = [UserEnvProfileHelper]::CreateProfile($agentSid, $Username, $sb, 260)
        if ($hr -ne 0 -and $hr -ne -2147024713) { # 0 or HRESULT_FROM_WIN32(ERROR_ALREADY_EXISTS)
            throw ("CreateProfile failed for $Username (HRESULT=0x{0:X8})." -f $hr)
        }
        $prof = Get-CimInstance Win32_UserProfile -Filter "SID='$agentSid'" -ErrorAction SilentlyContinue
        $profPath = if ($prof) { $prof.LocalPath } elseif ($sb.Length -gt 0) { $sb.ToString() } else { "" }
    }
    $ntuser = Join-Path $profPath "NTUSER.DAT"
    if (-not (Test-Path -LiteralPath $ntuser)) {
        throw "Unable to locate NTUSER.DAT for '$Username' at '$ntuser'."
    }

    if (-not (Test-Path -LiteralPath $minShellStateFile)) {
        if (Test-Path -LiteralPath $legacyMinShellStateFile) {
            Copy-Item -LiteralPath $legacyMinShellStateFile -Destination $minShellStateFile -Force
        } else {
            $origIniShell = (Get-ItemProperty -LiteralPath $iniBootKey -Name "Shell").Shell
            $minState = @{
                origIniFileMappingShell = $origIniShell
                agentSid = $agentSid
                username = $Username
                enabled = $true
            } | ConvertTo-Json -Compress
            [System.IO.File]::WriteAllText($minShellStateFile, $minState + "`n", [System.Text.UTF8Encoding]::new($false))
        }
    }

    # Edit agent NTUSER.DAT Winlogon\Shell BEFORE flipping machine-wide HKLM IniFileMapping to USR:
    $shellCmd = "`"$adminAgentExe`" --watch `"$bootFile`""
    Invoke-EditAgentWinlogonShell -TargetSid $agentSid -NtUserDat $ntuser -ShellValue $shellCmd
    Set-ItemProperty -LiteralPath $iniBootKey -Name "Shell" -Value "USR:Software\Microsoft\Windows NT\CurrentVersion\Winlogon"
    Write-Output "[MinimalShell] Enabled per-user No-Explorer shell for '$Username' via IniFileMapping USR: (standard accounts without custom HKCU Winlogon\Shell keep Explorer)."
} elseif ((Test-Path -LiteralPath $minShellStateFile) -or (Test-Path -LiteralPath $legacyMinShellStateFile)) {
    $activeStateFile = if (Test-Path -LiteralPath $minShellStateFile) { $minShellStateFile } else { $legacyMinShellStateFile }
    $minState = Get-Content -LiteralPath $activeStateFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $origIni = if ($minState.origIniFileMappingShell) { [string]$minState.origIniFileMappingShell } else { "SYS:Microsoft\Windows NT\CurrentVersion\Winlogon" }
    Set-ItemProperty -LiteralPath $iniBootKey -Name "Shell" -Value $origIni
    $prof = Get-CimInstance Win32_UserProfile -Filter "SID='$agentSid'" -ErrorAction SilentlyContinue
    if ($prof -and $prof.LocalPath) {
        Invoke-EditAgentWinlogonShell -TargetSid $agentSid -NtUserDat (Join-Path $prof.LocalPath "NTUSER.DAT") -Remove
    }
    Remove-Item -LiteralPath $minShellStateFile -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $legacyMinShellStateFile -Force -ErrorAction SilentlyContinue
    Write-Output "[MinimalShell] Reverted to standard Explorer shell."
}

# Final step: persist credentials only after all privileged steps succeeded
if ($sameHostUser) {
    $credDir = Join-Path $env:LOCALAPPDATA "AgyComputer"
    New-Item -ItemType Directory -Path $credDir -Force | Out-Null
    $credFile = Join-Path $credDir "agent_cred.dpapi"
    $encBytes = [System.Security.Cryptography.ProtectedData]::Protect($plainBytes, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser)
    [System.IO.File]::WriteAllBytes($credFile, $encBytes)
    Write-Output "[5/5] Credential encrypted with DPAPI (CurrentUser) -> $credFile"
} else {
    [System.IO.File]::WriteAllBytes($handoffFull, $plainBytes)
    Write-Output "[5/5] Alternate-admin UAC: staged credential handoff in ACL-sealed sessions dir for host SID $($hostSidObj.Value)."
}

Write-Output "Setup complete! Runtime now requires ZERO schtasks, ZERO SYSTEM, ZERO Admin user creation."
