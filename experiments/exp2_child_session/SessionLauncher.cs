using System;
using System.IO;
using System.Runtime.InteropServices;

// Tiny LocalSystem bridge: launches an executable inside target WTS SessionId on WinSta0\Default!
class SessionLauncher
{
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFO
    {
        public int cb;
        public string lpReserved, lpDesktop, lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct PROCESS_INFORMATION
    {
        public IntPtr hProcess, hThread;
        public uint dwProcessId, dwThreadId;
    }

    [DllImport("wtsapi32.dll", SetLastError = true)]
    static extern bool WTSQueryUserToken(uint SessionId, out IntPtr phToken);

    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool DuplicateTokenEx(IntPtr hExistingToken, uint dwDesiredAccess, IntPtr lpTokenAttributes, int ImpersonationLevel, int TokenType, out IntPtr phNewToken);

    [DllImport("userenv.dll", SetLastError = true)]
    static extern bool CreateEnvironmentBlock(out IntPtr lpEnvironment, IntPtr hToken, bool bInherit);

    [DllImport("userenv.dll", SetLastError = true)]
    static extern bool DestroyEnvironmentBlock(IntPtr lpEnvironment);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcessAsUser(
        IntPtr hToken, string lpApplicationName, string lpCommandLine,
        IntPtr lpProcessAttributes, IntPtr lpThreadAttributes,
        bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment,
        string lpCurrentDirectory, ref STARTUPINFO lpStartupInfo,
        out PROCESS_INFORMATION lpProcessInformation);

    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
    [DllImport("advapi32.dll", SetLastError = true)] static extern bool OpenProcessToken(IntPtr hProc, uint acc, out IntPtr hTok);
    [DllImport("advapi32.dll", SetLastError = true)] static extern bool SetTokenInformation(IntPtr hTok, int cls, ref uint val, int len);

    static int Main(string[] args)
    {
        string logPath = @"<REPO_ROOT>\experiments\exp2_child_session\out\launcher.log";
        Directory.CreateDirectory(Path.GetDirectoryName(logPath));
        try
        {
            if (args.Length < 2) { File.WriteAllText(logPath, "Usage: SessionLauncher <sessionId> <cmdLine> [--system]"); return 1; }
            uint sid = uint.Parse(args[0]);
            bool asSystem = args[args.Length - 1] == "--system";
            int cmdCount = asSystem ? args.Length - 2 : args.Length - 1;
            string cmd = string.Join(" ", args, 1, cmdCount);

            IntPtr primTok;
            IntPtr env = IntPtr.Zero;
            if (asSystem)
            {
                IntPtr curTok;
                OpenProcessToken(System.Diagnostics.Process.GetCurrentProcess().Handle, 0x000F01FF, out curTok);
                DuplicateTokenEx(curTok, 0x10000000, IntPtr.Zero, 2, 1, out primTok);
                CloseHandle(curTok);
                SetTokenInformation(primTok, 12 /*TokenSessionId*/, ref sid, 4);
            }
            else
            {
                IntPtr userTok;
                if (!WTSQueryUserToken(sid, out userTok))
                {
                    File.WriteAllText(logPath, "WTSQueryUserToken(" + sid + ") failed: " + Marshal.GetLastWin32Error());
                    return 2;
                }
                if (!DuplicateTokenEx(userTok, 0x10000000, IntPtr.Zero, 2, 1, out primTok))
                {
                    File.WriteAllText(logPath, "DuplicateTokenEx failed: " + Marshal.GetLastWin32Error());
                    CloseHandle(userTok);
                    return 3;
                }
                CloseHandle(userTok);
                CreateEnvironmentBlock(out env, primTok, false);
            }

            var si = new STARTUPINFO();
            si.cb = Marshal.SizeOf(si);
            si.lpDesktop = @"WinSta0\Default";
            PROCESS_INFORMATION pi;
            uint flags = env != IntPtr.Zero ? 0x00000400u : 0u;
            bool ok = CreateProcessAsUser(primTok, null, cmd, IntPtr.Zero, IntPtr.Zero, false, flags, env, null, ref si, out pi);
            int err = Marshal.GetLastWin32Error();
            if (env != IntPtr.Zero) DestroyEnvironmentBlock(env);
            CloseHandle(primTok);

            if (!ok)
            {
                File.WriteAllText(logPath, "CreateProcessAsUser failed: " + err + " cmd=" + cmd);
                return 4;
            }
            File.WriteAllText(logPath, "OK spawned PID=" + pi.dwProcessId + " in Session=" + sid + " asSystem=" + asSystem + " cmd=" + cmd);
            CloseHandle(pi.hProcess);
            CloseHandle(pi.hThread);
            return 0;
        }
        catch (Exception ex)
        {
            File.WriteAllText(logPath, "EXC: " + ex.ToString());
            return 5;
        }
    }
}
