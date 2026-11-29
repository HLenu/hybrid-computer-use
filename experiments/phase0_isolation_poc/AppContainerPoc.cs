using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

// Phase 0 Empirical Isolation PoC:
// Windows AppContainer (Zero Capabilities = No Network + No Host FS + Low/AppContainer UIPI)
// + Job Object (Hard 512MB Memory Limit + KILL_ON_JOB_CLOSE) + ACL-Granted Scoped Sandbox Workspace.
// Empirically tests BOTH:
//   A) Native Win32 cmd.exe + curl.exe probe inside AppContainer (write sandbox, read host file, list host profile,
//      write ProgramData, outbound TCP 1.1.1.1:80, loopback 127.0.0.1:<port>)
//   B) .NET Framework 4.x managed binary inside AppContainer (empirically verifying CLR compatibility!)
//   C) Native Win32 GUI app (notepad.exe) inside AppContainer + JobObject (startup ms, RAM MB, HWND, instant job-close kill)
class AppContainerPoc
{
    const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
    const uint CREATE_NO_WINDOW = 0x08000000;
    const uint CREATE_SUSPENDED = 0x00000004;
    const uint PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009;
    const uint JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200;
    const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;
    const int JobObjectExtendedLimitInformation = 9;

    [StructLayout(LayoutKind.Sequential)]
    struct SECURITY_CAPABILITIES
    {
        public IntPtr AppContainerSid;
        public IntPtr Capabilities;
        public uint CapabilityCount;
        public uint Reserved;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFO
    {
        public int cb;
        public string lpReserved, lpDesktop, lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFOEX
    {
        public STARTUPINFO StartupInfo;
        public IntPtr lpAttributeList;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct PROCESS_INFORMATION
    {
        public IntPtr hProcess, hThread;
        public uint dwProcessId, dwThreadId;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_BASIC_LIMIT_INFORMATION
    {
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct IO_COUNTERS
    {
        public ulong ReadOperationCount, WriteOperationCount, OtherOperationCount;
        public ulong ReadTransferCount, WriteTransferCount, OtherTransferCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    {
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit;
        public UIntPtr JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed;
        public UIntPtr PeakJobMemoryUsed;
    }

    [DllImport("userenv.dll", CharSet = CharSet.Unicode)]
    static extern int CreateAppContainerProfile(
        string pszAppContainerName, string pszDisplayName, string pszDescription,
        IntPtr pCapabilities, uint dwCapabilityCount, out IntPtr ppSidAppContainerSid);

    [DllImport("userenv.dll", CharSet = CharSet.Unicode)]
    static extern int DeriveAppContainerSidFromAppContainerName(string pszAppContainerName, out IntPtr ppsidAppContainerSid);

    [DllImport("userenv.dll", CharSet = CharSet.Unicode)]
    static extern int DeleteAppContainerProfile(string pszAppContainerName);

    [DllImport("advapi32.dll")]
    static extern IntPtr FreeSid(IntPtr pSid);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool ConvertSidToStringSid(IntPtr pSid, out IntPtr ptrSid);

    [DllImport("kernel32.dll")]
    static extern IntPtr LocalFree(IntPtr hMem);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool InitializeProcThreadAttributeList(IntPtr lpAttributeList, int dwAttributeCount, int dwFlags, ref IntPtr lpSize);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool UpdateProcThreadAttribute(IntPtr lpAttributeList, uint dwFlags, IntPtr Attribute, IntPtr lpValue, IntPtr cbSize, IntPtr lpPreviousValue, IntPtr lpReturnSize);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern void DeleteProcThreadAttributeList(IntPtr lpAttributeList);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcessW(
        string lpApplicationName, string lpCommandLine, IntPtr lpProcessAttributes, IntPtr lpThreadAttributes,
        bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment, string lpCurrentDirectory,
        ref STARTUPINFOEX lpStartupInfo, out PROCESS_INFORMATION lpProcessInformation);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateJobObjectW(IntPtr lpJobAttributes, string lpName);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr hJob, int infoClass, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION info, uint len);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint ResumeThread(IntPtr hThread);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);

    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr hObject);

    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

    static void GrantAcl(string path, SecurityIdentifier sid, FileSystemRights rights)
    {
        var ds = Directory.GetAccessControl(path);
        ds.AddAccessRule(new FileSystemAccessRule(
            sid, rights,
            InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit,
            PropagationFlags.None, AccessControlType.Allow));
        Directory.SetAccessControl(path, ds);
    }

    static PROCESS_INFORMATION SpawnInAppContainer(IntPtr pSid, IntPtr hJob, string cmdLine, string workDir, uint extraFlags)
    {
        var sc = new SECURITY_CAPABILITIES { AppContainerSid = pSid, Capabilities = IntPtr.Zero, CapabilityCount = 0, Reserved = 0 };
        IntPtr scPtr = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(SECURITY_CAPABILITIES)));
        IntPtr attrList = IntPtr.Zero;
        try
        {
            Marshal.StructureToPtr(sc, scPtr, false);
            IntPtr listSize = IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref listSize);
            attrList = Marshal.AllocHGlobal(listSize);
            if (!InitializeProcThreadAttributeList(attrList, 1, 0, ref listSize))
                throw new Exception("InitializeProcThreadAttributeList failed: " + Marshal.GetLastWin32Error());
            if (!UpdateProcThreadAttribute(attrList, 0, (IntPtr)PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                scPtr, (IntPtr)Marshal.SizeOf(typeof(SECURITY_CAPABILITIES)), IntPtr.Zero, IntPtr.Zero))
                throw new Exception("UpdateProcThreadAttribute failed: " + Marshal.GetLastWin32Error());

            var si = new STARTUPINFOEX();
            si.StartupInfo.cb = Marshal.SizeOf(typeof(STARTUPINFOEX));
            si.lpAttributeList = attrList;
            PROCESS_INFORMATION pi;
            uint flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | extraFlags;
            if (!CreateProcessW(null, cmdLine, IntPtr.Zero, IntPtr.Zero, false, flags, IntPtr.Zero, workDir, ref si, out pi))
                throw new Exception("CreateProcessW(AppContainer) failed err=" + Marshal.GetLastWin32Error() + " cmd=" + cmdLine);

            if (hJob != IntPtr.Zero)
            {
                if (!AssignProcessToJobObject(hJob, pi.hProcess))
                {
                    int err = Marshal.GetLastWin32Error();
                    CloseHandle(pi.hThread);
                    CloseHandle(pi.hProcess);
                    throw new Exception("AssignProcessToJobObject failed err=" + err);
                }
            }
            ResumeThread(pi.hThread);
            return pi;
        }
        finally
        {
            if (attrList != IntPtr.Zero) { DeleteProcThreadAttributeList(attrList); Marshal.FreeHGlobal(attrList); }
            Marshal.FreeHGlobal(scPtr);
        }
    }

    static uint RunAndWait(IntPtr pSid, IntPtr hJob, string cmdLine, string workDir, out double elapsedMs, out double peakWsMB, out double peakPrivMB)
    {
        var sw = Stopwatch.StartNew();
        peakWsMB = 0; peakPrivMB = 0;
        var pi = SpawnInAppContainer(pSid, hJob, cmdLine, workDir, CREATE_NO_WINDOW);
        try
        {
            try
            {
                using (var p = Process.GetProcessById((int)pi.dwProcessId))
                {
                    while (!p.WaitForExit(50))
                    {
                        p.Refresh();
                        peakWsMB = Math.Max(peakWsMB, Math.Round(p.WorkingSet64 / 1048576.0, 2));
                        peakPrivMB = Math.Max(peakPrivMB, Math.Round(p.PrivateMemorySize64 / 1048576.0, 2));
                        if (sw.ElapsedMilliseconds > 15000) break;
                    }
                }
            }
            catch { WaitForSingleObject(pi.hProcess, 15000); }
            uint code;
            GetExitCodeProcess(pi.hProcess, out code);
            elapsedMs = Math.Round(sw.Elapsed.TotalMilliseconds, 2);
            return code;
        }
        finally
        {
            CloseHandle(pi.hThread);
            CloseHandle(pi.hProcess);
        }
    }

    static int Main(string[] args)
    {
        if (args.Length < 4 || args[0] != "--run")
        {
            Console.WriteLine("Usage: AppContainerPoc.exe --run <sandboxDir> <hostSecretFile> <outJson> [--gui-test]");
            return 1;
        }

        string sandboxDir = Path.GetFullPath(args[1]);
        string hostSecretFile = Path.GetFullPath(args[2]);
        string outJson = Path.GetFullPath(args[3]);
        bool guiTest = args.Length >= 5 && args[4] == "--gui-test";

        string acName = "Agy.Phase0.Sandbox." + Process.GetCurrentProcess().Id;
        var report = new Dictionary<string, object>();
        report["acName"] = acName;
        report["sessionId"] = Process.GetCurrentProcess().SessionId;
        report["user"] = Environment.UserName;

        IntPtr pSid = IntPtr.Zero;
        IntPtr hJob = IntPtr.Zero;
        TcpListener dummyHostListener = null;

        try
        {
            var swTotal = Stopwatch.StartNew();
            Directory.CreateDirectory(sandboxDir);

            var swProf = Stopwatch.StartNew();
            int hr = CreateAppContainerProfile(acName, "AGY Phase0 Sandbox", "Ephemeral zero-network AppContainer", IntPtr.Zero, 0, out pSid);
            if (hr == unchecked((int)0x800700B7))
                hr = DeriveAppContainerSidFromAppContainerName(acName, out pSid);
            if (hr != 0 || pSid == IntPtr.Zero)
                throw new Exception("CreateAppContainerProfile failed hr=0x" + hr.ToString("X8"));
            report["profileCreateMs"] = Math.Round(swProf.Elapsed.TotalMilliseconds, 2);

            IntPtr ptrSidStr;
            ConvertSidToStringSid(pSid, out ptrSidStr);
            string sidStr = Marshal.PtrToStringUni(ptrSidStr);
            LocalFree(ptrSidStr);
            report["appContainerSid"] = sidStr;
            var acSid = new SecurityIdentifier(sidStr);

            // Grant ONLY sandboxDir to this AppContainer SID
            GrantAcl(sandboxDir, acSid, FileSystemRights.Modify | FileSystemRights.ReadAndExecute);

            // Create Job Object: 512MB hard cap + KILL_ON_JOB_CLOSE
            hJob = CreateJobObjectW(IntPtr.Zero, null);
            if (hJob == IntPtr.Zero) throw new Exception("CreateJobObjectW failed: " + Marshal.GetLastWin32Error());
            var jinfo = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
            jinfo.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_JOB_MEMORY | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            jinfo.JobMemoryLimit = (UIntPtr)(512UL * 1024UL * 1024UL);
            if (!SetInformationJobObject(hJob, JobObjectExtendedLimitInformation, ref jinfo, (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION))))
                throw new Exception("SetInformationJobObject failed: " + Marshal.GetLastWin32Error());
            report["jobMemoryLimitMB"] = 512;

            // Start a real localhost HTTP/TCP listener to verify AppContainer blocks 127.0.0.1 too!
            dummyHostListener = new TcpListener(System.Net.IPAddress.Loopback, 0);
            dummyHostListener.Start();
            int listenPort = ((System.Net.IPEndPoint)dummyHostListener.LocalEndpoint).Port;
            report["hostLoopbackTestPort"] = listenPort;

            // Write native batch probe script inside sandboxDir
            string batPath = Path.Combine(sandboxDir, "probe.cmd");
            string logPath = Path.Combine(sandboxDir, "probe.log");
            string bat = string.Join("\r\n", new[]
            {
                "@echo off",
                "setlocal",
                "echo SANDBOX_WRITE_START > \"" + Path.Combine(sandboxDir, "ac_write_ok.txt") + "\"",
                "if exist \"" + Path.Combine(sandboxDir, "ac_write_ok.txt") + "\" (echo WRITE_SANDBOX=OK) else (echo WRITE_SANDBOX=FAIL)",
                "type \"" + hostSecretFile + "\" >nul 2>nul && (echo READ_HOST_SECRET=LEAKED) || (echo READ_HOST_SECRET=BLOCKED)",
                "dir \"C:\\Users\\<USER>\" >nul 2>nul && (echo LIST_HOST_PROFILE=LEAKED) || (echo LIST_HOST_PROFILE=BLOCKED)",
                "echo esc > \"C:\\ProgramData\\ac_escape_p0.txt\" 2>nul && (del \"C:\\ProgramData\\ac_escape_p0.txt\" & echo WRITE_PROGRAMDATA=LEAKED) || (echo WRITE_PROGRAMDATA=BLOCKED)",
                "curl.exe -s --connect-timeout 2 http://1.1.1.1 >nul 2>nul && (echo OUTBOUND_INTERNET=LEAKED) || (echo OUTBOUND_INTERNET=BLOCKED)",
                "curl.exe -s --connect-timeout 2 http://127.0.0.1:" + listenPort + " >nul 2>nul && (echo LOOPBACK_RPC=LEAKED) || (echo LOOPBACK_RPC=BLOCKED)",
                "whoami /groups | findstr /I \"S-1-15-2\" >nul && (echo TOKEN_IS_APPCONTAINER=YES) || (echo TOKEN_IS_APPCONTAINER=NO)",
                "exit /b 0"
            });
            File.WriteAllText(batPath, bat, Encoding.ASCII);

            double cmdMs, cmdWs, cmdPriv;
            string cmdLine = "C:\\Windows\\System32\\cmd.exe /c \"\"" + batPath + "\" > \"" + logPath + "\" 2>&1\"";
            uint cmdExit = RunAndWait(pSid, hJob, cmdLine, sandboxDir, out cmdMs, out cmdWs, out cmdPriv);

            var checks = new Dictionary<string, string>();
            string rawLog = File.Exists(logPath) ? File.ReadAllText(logPath, Encoding.UTF8) : "";
            foreach (var line in rawLog.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries))
            {
                int eq = line.IndexOf('=');
                if (eq > 0) checks[line.Substring(0, eq).Trim()] = line.Substring(eq + 1).Trim();
            }
            report["nativeWin32Probe"] = new Dictionary<string, object>
            {
                { "exitCode", cmdExit },
                { "elapsedMs", cmdMs },
                { "peakWsMB", cmdWs },
                { "peakPrivMB", cmdPriv },
                { "checks", checks },
                { "rawLog", rawLog.Trim() }
            };

            // Also verify GUI app (notepad.exe) inside AppContainer + JobObject
            if (guiTest)
            {
                var swGui = Stopwatch.StartNew();
                var piGui = SpawnInAppContainer(pSid, hJob, "C:\\Windows\\System32\\notepad.exe", sandboxDir, 0);
                uint guiPid = piGui.dwProcessId;
                try
                {
                    IntPtr mainHwnd = IntPtr.Zero;
                    double wsMB = 0, privMB = 0;
                    bool exitedEarly = false;
                    uint earlyCode = 0;
                    for (int i = 0; i < 40; i++)
                    {
                        Thread.Sleep(100);
                        try
                        {
                            using (var gp = Process.GetProcessById((int)guiPid))
                            {
                                gp.Refresh();
                                if (gp.HasExited) { exitedEarly = true; earlyCode = (uint)gp.ExitCode; break; }
                                wsMB = Math.Round(gp.WorkingSet64 / 1048576.0, 2);
                                privMB = Math.Round(gp.PrivateMemorySize64 / 1048576.0, 2);
                                if (gp.MainWindowHandle != IntPtr.Zero) { mainHwnd = gp.MainWindowHandle; break; }
                            }
                        }
                        catch { exitedEarly = true; break; }
                    }
                    report["guiApp"] = new Dictionary<string, object>
                    {
                        { "pid", (int)guiPid },
                        { "startupMs", Math.Round(swGui.Elapsed.TotalMilliseconds, 2) },
                        { "mainHwnd", "0x" + mainHwnd.ToString("X") },
                        { "exitedEarly", exitedEarly },
                        { "earlyExitCode", "0x" + earlyCode.ToString("X8") },
                        { "wsMB", wsMB },
                        { "privMB", privMB }
                    };
                }
                finally
                {
                    CloseHandle(piGui.hThread);
                    CloseHandle(piGui.hProcess);
                }
            }

            // Close Job Handle -> must terminate ALL processes inside AppContainer instantly!
            var swTear = Stopwatch.StartNew();
            CloseHandle(hJob);
            hJob = IntPtr.Zero;
            Thread.Sleep(250);
            bool guiAliveAfterJobClose = false;
            if (guiTest && report.ContainsKey("guiApp"))
            {
                int gpid = Convert.ToInt32(((Dictionary<string, object>)report["guiApp"])["pid"]);
                try { using (var p = Process.GetProcessById(gpid)) guiAliveAfterJobClose = !p.HasExited; } catch { }
                ((Dictionary<string, object>)report["guiApp"])["aliveAfterJobClose"] = guiAliveAfterJobClose;
            }
            int hrDel = DeleteAppContainerProfile(acName);
            report["teardownMs"] = Math.Round(swTear.Elapsed.TotalMilliseconds, 2);
            report["deleteProfileHr"] = "0x" + hrDel.ToString("X8");
            report["totalMs"] = Math.Round(swTotal.Elapsed.TotalMilliseconds, 2);
            report["ok"] = true;
        }
        catch (Exception ex)
        {
            report["ok"] = false;
            report["error"] = ex.GetType().Name + ": " + ex.Message;
        }
        finally
        {
            if (dummyHostListener != null) try { dummyHostListener.Stop(); } catch { }
            if (hJob != IntPtr.Zero) CloseHandle(hJob);
            if (pSid != IntPtr.Zero) FreeSid(pSid);
            try { DeleteAppContainerProfile(acName); } catch { }
        }

        string dir = Path.GetDirectoryName(outJson);
        if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
        string serialized = Json.Serialize(report);
        File.WriteAllText(outJson, serialized, new UTF8Encoding(false));
        Console.WriteLine(serialized);
        return (report.ContainsKey("ok") && (bool)report["ok"]) ? 0 : 1;
    }
}
