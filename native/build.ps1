$ErrorActionPreference = "Stop"
$csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$wpf = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\WPF"
$root = Split-Path -Parent $PSScriptRoot
$bin = Join-Path $root "bin"
$commonInfo = Join-Path $PSScriptRoot "CommonAssemblyInfo.cs"
$manifest = Join-Path $PSScriptRoot "app.manifest"
New-Item -ItemType Directory -Path $bin -Force | Out-Null

Write-Output "Building AgySessionLauncher.exe (legacy fallback only)..."
& $csc /nologo /platform:x64 /optimize+ /win32manifest:"$manifest" /out:"$bin\AgySessionLauncher.exe" "$commonInfo" "$PSScriptRoot\AgySessionLauncher.cs"
if ($LASTEXITCODE -ne 0) { throw "Failed to build AgySessionLauncher.exe" }

Write-Output "Building AgySessionAgent.exe..."
& $csc /nologo /platform:x64 /optimize+ /target:winexe /win32manifest:"$manifest" /out:"$bin\AgySessionAgent.exe" `
    /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:System.Web.Extensions.dll `
    /r:"$wpf\UIAutomationClient.dll" /r:"$wpf\UIAutomationTypes.dll" /r:"$wpf\WindowsBase.dll" `
    "$commonInfo" "$PSScriptRoot\AgySessionAgent.cs"
if ($LASTEXITCODE -ne 0) { throw "Failed to build AgySessionAgent.exe" }

Write-Output "Building AgyChildSessionHost.exe..."
& $csc /nologo /platform:x64 /optimize+ /target:winexe /win32manifest:"$manifest" /out:"$bin\AgyChildSessionHost.exe" `
    /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:System.Web.Extensions.dll /r:Microsoft.CSharp.dll `
    "$commonInfo" "$PSScriptRoot\AgyChildSessionHost.cs"
if ($LASTEXITCODE -ne 0) { throw "Failed to build AgyChildSessionHost.exe" }

Write-Output "Building AgyHiddenDesktopAgent.exe..."
& $csc /nologo /platform:x64 /optimize+ /target:winexe /win32manifest:"$manifest" /out:"$bin\AgyHiddenDesktopAgent.exe" `
    /r:System.Drawing.dll /r:System.Web.Extensions.dll `
    /r:"$wpf\UIAutomationClient.dll" /r:"$wpf\UIAutomationTypes.dll" /r:"$wpf\WindowsBase.dll" `
    "$commonInfo" "$PSScriptRoot\AgyHiddenDesktopAgent.cs"
if ($LASTEXITCODE -ne 0) { throw "Failed to build AgyHiddenDesktopAgent.exe" }

Write-Output "Building AgySandboxRunner.exe..."
& $csc /nologo /platform:x64 /optimize+ /target:exe /win32manifest:"$manifest" /out:"$bin\AgySandboxRunner.exe" `
    /r:System.Web.Extensions.dll `
    "$commonInfo" "$PSScriptRoot\AgySandboxRunner.cs"
if ($LASTEXITCODE -ne 0) { throw "Failed to build AgySandboxRunner.exe" }

Write-Output "All native x64 binaries built cleanly with AssemblyInfo + Win32 manifest in $bin"
Get-ChildItem $bin | Format-Table Name, Length, LastWriteTime -AutoSize
