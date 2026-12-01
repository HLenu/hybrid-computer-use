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
    [string]$SharedRoot = "C:\ProgramData\AgyComputer"
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Security

$repoRoot = Split-Path -Parent $PSScriptRoot
$agentExe = Join-Path $repoRoot "bin\AgySessionAgent.exe"
if (-not (Test-Path $agentExe)) {
    throw "Missing $agentExe. Run native\build.ps1 first."
}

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
$currentIdentity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
if ($existing) {
    if ($existing.SID -eq $currentIdentity.User -or [int]($existing.SID.Value.Split('-')[-1]) -lt 1000) {
        throw "Use a separate non-built-in local account for the agent."
    }
    $agent = $existing
} else {
    $agent = New-LocalUser -Name $Username -Password $secPass -FullName "Antigravity Desktop Agent" `
        -Description "Antigravity isolated desktop agent (non-Admin)" `
        -PasswordNeverExpires -UserMayNotChangePassword
}
$allowedAgentGroups = @('S-1-5-32-545', 'S-1-5-32-555')
foreach ($group in Get-LocalGroup) {
    $membership = Get-LocalGroupMember -SID $group.SID | Where-Object { $_.SID -eq $agent.SID }
    if ($group.SID.Value -in $allowedAgentGroups) {
        if (-not $membership) { Add-LocalGroupMember -SID $group.SID -Member $agent.SID }
    } elseif ($membership) {
        Remove-LocalGroupMember -SID $group.SID -Member $agent.SID -Confirm:$false
    }
}
if ($existing) {
    Set-LocalUser -Name $Username -Password $secPass -PasswordNeverExpires $true -UserMayChangePassword $false
}
Write-Output "[2/5] Standard user '$Username' ready (groups: Users + Remote Desktop Users ONLY, non-Admin)."

# 3. Store password encrypted via DPAPI (CurrentUser scope — zero plaintext on disk)
$credDir = Join-Path $env:LOCALAPPDATA "AgyComputer"
New-Item -ItemType Directory -Path $credDir -Force | Out-Null
$credFile = Join-Path $credDir "agent_cred.dpapi"
$payloadJson = (@{ username = $Username; password = $rawPass; sharedRoot = $SharedRoot; taskName = $TaskName } | ConvertTo-Json -Compress)
$plainBytes = [System.Text.Encoding]::UTF8.GetBytes($payloadJson)
$encBytes = [System.Security.Cryptography.ProtectedData]::Protect($plainBytes, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser)
[System.IO.File]::WriteAllBytes($credFile, $encBytes)
Write-Output "[3/5] Credential encrypted with DPAPI (CurrentUser) -> $credFile"

# 4. Create ACL-hardened control-plane vs workspace directories (purge stale ACEs on re-run!)
#    - SharedRoot: agent user gets Traverse/Read (This folder only, NO inheritance, NO write)
#    - sessions\ & sandbox\: host/SYSTEM/Admins ONLY (ZERO access for agent user!)
#    - workspace\: agent user gets Modify (OI)(CI)
$workspaceDir = Join-Path $SharedRoot "workspace"
$sessionsDir = Join-Path $SharedRoot "sessions"
$sandboxDir = Join-Path $SharedRoot "sandbox"
foreach ($directory in @($SharedRoot, $workspaceDir, $sessionsDir, $sandboxDir)) {
    $item = New-Item -ItemType Directory -Path $directory -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "The runtime directory must be a regular directory: $directory"
    }
}

$inherit = [System.Security.AccessControl.InheritanceFlags]"ContainerInherit,ObjectInherit"
$noInherit = [System.Security.AccessControl.InheritanceFlags]::None
$prop = [System.Security.AccessControl.PropagationFlags]::None
$allow = [System.Security.AccessControl.AccessControlType]::Allow
$systemSid = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$administratorsSid = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')

function Set-CleanDirAcl {
    param(
        [string]$Path,
        [System.Security.AccessControl.FileSystemAccessRule[]]$Rules
    )
    $sec = Get-Acl -LiteralPath $Path
    $sec.SetAccessRuleProtection($true, $false)
    foreach ($rule in $sec.GetAccessRules($true, $false, [System.Security.Principal.SecurityIdentifier])) {
        $sec.RemoveAccessRuleAll($rule)
    }
    $sec.SetOwner($currentIdentity.User)
    foreach ($r in $Rules) { $sec.AddAccessRule($r) }
    Set-Acl -LiteralPath $Path -AclObject $sec
}

$adminRules = @(
    (New-Object System.Security.AccessControl.FileSystemAccessRule($systemSid, "FullControl", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule($administratorsSid, "FullControl", $inherit, $prop, $allow)),
    (New-Object System.Security.AccessControl.FileSystemAccessRule($currentIdentity.User, "FullControl", $inherit, $prop, $allow))
)

# SharedRoot: agent user can only traverse/read non-inherited root (cannot write/delete or inherit into sessions/sandbox)
$rootRules = $adminRules + @(
    (New-Object System.Security.AccessControl.FileSystemAccessRule($agent.SID, "ReadAndExecute", $noInherit, $prop, $allow))
)
Set-CleanDirAcl -Path $SharedRoot -Rules $rootRules

# Control-plane metadata & AppContainer sandboxes: completely sealed from AgyDesktopAgent!
Set-CleanDirAcl -Path $sessionsDir -Rules $adminRules
Set-CleanDirAcl -Path $sandboxDir -Rules $adminRules

# Workspace: agent user has Modify strictly under workspace\
$wsRules = $adminRules + @(
    (New-Object System.Security.AccessControl.FileSystemAccessRule($agent.SID, "Modify", $inherit, $prop, $allow))
)
Set-CleanDirAcl -Path $workspaceDir -Rules $wsRules

# Ensure the agent user can read/execute the repo bin folder
icacls (Join-Path $repoRoot "bin") /grant "*$($agent.SID.Value):(OI)(CI)RX" /Q | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Failed to grant binary read/execute access to the agent account." }
Write-Output "[4/5] ACL-hardened directories ready (root=RX-only, sessions/sandbox=sealed, workspace=Modify) -> $SharedRoot"

# 5. Register ONE non-SYSTEM At-Logon Scheduled Task running as $Username (RunLevel=Limited)
$bootFile = Join-Path $SharedRoot "session_boot.json"
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
$action = New-ScheduledTaskAction -Execute $agentExe -Argument "--watch `"$bootFile`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\$Username"
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$Username" -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 0) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Output "[5/5] Non-SYSTEM At-Logon task '$TaskName' registered (Principal=$Username, RunLevel=Limited)."
Write-Output "Setup complete! Runtime now requires ZERO schtasks, ZERO SYSTEM, ZERO Admin user creation."
