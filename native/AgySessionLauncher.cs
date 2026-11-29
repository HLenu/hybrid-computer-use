using System;
using System.IO;
using System.Runtime.InteropServices;

// LocalSystem bridge invoked transiently to start AgySessionAgent.exe inside target WTS SessionId.
class AgySessionLauncher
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

    static int Main(string[] args)
    {
        // Args: <sessionId> <logPath> <exePath> [exeArgs...]
        if (args.Length < 3) return 1;
        uint sid = uint.Parse(args[0]);
        string logPath = args[1];
        string exePath = args[2];
        string extraArgs = args.Length > 3 ? " " + string.Join(" ", args, 3, args.Length - 3) : "";
        string cmd = "\"" + exePath + "\"" + extraArgs;

        try
        {
            IntPtr userTok;
            if (!WTSQueryUserToken(sid, out userTok))
            {
                File.WriteAllText(logPath, "ERR WTSQueryUserToken(" + sid + "): " + Marshal.GetLastWin32Error());
                return 2;
            }
            IntPtr primTok;
            if (!DuplicateTokenEx(userTok, 0x10000000, IntPtr.Zero, 2, 1, out primTok))
            {
                File.WriteAllText(logPath, "ERR DuplicateTokenEx: " + Marshal.GetLastWin32Error());
                CloseHandle(userTok);
                return 3;
            }
            CloseHandle(userTok);

            IntPtr env = IntPtr.Zero;
            CreateEnvironmentBlock(out env, primTok, false);

            var si = new STARTUPINFO();
            si.cb = Marshal.SizeOf(si);
            si.lpDesktop = @"WinSta0\Default";
            PROCESS_INFORMATION pi = default(PROCESS_INFORMATION);
            uint flags = env != IntPtr.Zero ? 0x00000400u : 0u; // CREATE_UNICODE_ENVIRONMENT (winexe needs no CREATE_NO_WINDOW)
            bool ok = false;
            int err = 0;
            string workDir = Path.GetDirectoryName(exePath);
            for (int attempt = 0; attempt < 6; attempt++)
            {
                ok = CreateProcessAsUser(primTok, exePath, cmd, IntPtr.Zero, IntPtr.Zero, false, flags, env, workDir, ref si, out pi);
                err = Marshal.GetLastWin32Error();
                if (ok) break;
                System.Threading.Thread.Sleep(500);
            }
            if (env != IntPtr.Zero) DestroyEnvironmentBlock(env);
            CloseHandle(primTok);

            if (!ok)
            {
                File.WriteAllText(logPath, "ERR CreateProcessAsUser: " + err + " exe=" + exePath + " cmd=" + cmd);
                return 4;
            }
            File.WriteAllText(logPath, "OK pid=" + pi.dwProcessId + " session=" + sid);
            CloseHandle(pi.hProcess);
            CloseHandle(pi.hThread);
            return 0;
        }
        catch (Exception ex)
        {
            File.WriteAllText(logPath, "ERR EXC: " + ex.Message);
            return 5;
        }
    }
}
