using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32;
using Microsoft.Win32.SafeHandles;

// Antigravity Windows AppContainer + JobObject Sandbox Runner (M2 Option A).
// Runs OUTSIDE AppContainer as a minimal, zero-resident-overhead host supervisor that:
//   - provision : creates an isolated AppContainer Profile + strictly ACL'd sandbox directory
//   - exec      : launches untrusted CLI/script workloads INSIDE AppContainer + JobObject + sanitized env
//   - cleanup   : deletes the AppContainer Profile and reparse-point-safely deletes the sandbox directory
//   - gc        : sweeps orphaned Agy.Sandbox.* profiles and dead sandbox directories
//
// Security invariants (Fail-Fast, NEVER silently downgrades to non-isolated execution):
//   1. Verifies TokenIsAppContainer == 1 and TokenAppContainerSid == expected SID BEFORE ResumeThread.
//   2. Places the child in its JobObject atomically at creation, even if the supervisor exits.
//   3. Enforces KILL_ON_JOB_CLOSE, JOB_MEMORY, ACTIVE_PROCESS, DIE_ON_UNHANDLED_EXCEPTION, and IOCP kill-on-limit.
//   4. Uses PROC_THREAD_ATTRIBUTE_HANDLE_LIST so ONLY child stdin/stdout/stderr pipe handles are inherited.
//   5. Strips host environment variables and redirects TEMP/TMP/USERPROFILE/APPDATA inside sandboxDir.
//   6. Never follows NTFS symlinks or junctions during workingDir validation or recursive cleanup.
class AgySandboxRunner
{
    const string ProfilePrefix = "Agy.Sandbox.";
    const string LifecycleMutexName = @"Local\AgyComputerSandboxLifecycle";
    const string AppContainerMappingsKey = @"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Mappings";
    const string InternetClientCapabilitySid = "S-1-15-3-1";

    const uint CREATE_SUSPENDED = 0x00000004;
    const uint CREATE_UNICODE_ENVIRONMENT = 0x00000400;
    const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
    const uint CREATE_NO_WINDOW = 0x08000000;

    const int STARTF_USESHOWWINDOW = 0x00000001;
    const int STARTF_USESTDHANDLES = 0x00000100;
    const short SW_HIDE = 0;

    const uint HANDLE_FLAG_INHERIT = 0x00000001;
    const uint SE_GROUP_ENABLED = 0x00000004;

    const int PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002;
    const int PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009;
    const int PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D;

    const int JobObjectBasicAccountingInformation = 1;
    const int JobObjectBasicUIRestrictions = 4;
    const int JobObjectAssociateCompletionPortInformation = 7;
    const int JobObjectExtendedLimitInformation = 9;

    const uint JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008;
    const uint JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200;
    const uint JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400;
    const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;

    const uint JOB_OBJECT_UILIMIT_READCLIPBOARD = 0x00000002;
    const uint JOB_OBJECT_UILIMIT_WRITECLIPBOARD = 0x00000004;
    const uint JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS = 0x00000008;
    const uint JOB_OBJECT_UILIMIT_DISPLAYSETTINGS = 0x00000010;
    const uint JOB_OBJECT_UILIMIT_DESKTOP = 0x00000040;
    const uint JOB_OBJECT_UILIMIT_EXITWINDOWS = 0x00000080;

    const uint JOB_OBJECT_MSG_ACTIVE_PROCESS_LIMIT = 3;
    const uint JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO = 4;
    const uint JOB_OBJECT_MSG_ABNORMAL_EXIT_PROCESS = 8;
    const uint JOB_OBJECT_MSG_PROCESS_MEMORY_LIMIT = 9;
    const uint JOB_OBJECT_MSG_JOB_MEMORY_LIMIT = 10;

    const uint WAIT_OBJECT_0 = 0x00000000;
    const uint WAIT_TIMEOUT = 0x00000102;
    const uint INFINITE = 0xFFFFFFFF;

    const uint SEM_FAILCRITICALERRORS = 0x0001;
    const uint SEM_NOGPFAULTERRORBOX = 0x0002;

    const uint TOKEN_QUERY = 0x0008;
    const int TokenIsAppContainer = 29;
    const int TokenAppContainerSid = 31;
    const uint PROCESS_QUERY_LIMITED_INFORMATION = 0x1000;

    const uint GENERIC_READ = 0x80000000;
    const uint FILE_SHARE_READ = 0x00000001;
    const uint OPEN_EXISTING = 3;
    const uint FILE_FLAG_BACKUP_SEMANTICS = 0x02000000;
    const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400;
    const uint VOLUME_NAME_DOS = 0x0;

    const uint STATUS_DLL_INIT_FAILED = 0xC0000142;
    const uint HRESULT_DLL_INIT_FAILED = 0x8007045A;
    const uint STATUS_NO_MEMORY = 0xC0000017;
    const uint STATUS_QUOTA_EXCEEDED = 0xC0000044;

    static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);
    static readonly IntPtr IOCP_STOP_KEY = new IntPtr(0x53544F50);

    [StructLayout(LayoutKind.Sequential)]
    struct SECURITY_ATTRIBUTES
    {
        public int nLength;
        public IntPtr lpSecurityDescriptor;
        [MarshalAs(UnmanagedType.Bool)]
        public bool bInheritHandle;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct SID_AND_ATTRIBUTES
    {
        public IntPtr Sid;
        public uint Attributes;
    }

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

    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
    {
        public long TotalUserTime;
        public long TotalKernelTime;
        public long ThisPeriodTotalUserTime;
        public long ThisPeriodTotalKernelTime;
        public uint TotalPageFaultCount;
        public uint TotalProcesses;
        public uint ActiveProcesses;
        public uint TotalTerminatedProcesses;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_BASIC_UI_RESTRICTIONS
    {
        public uint UIRestrictionsClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_ASSOCIATE_COMPLETION_PORT
    {
        public IntPtr CompletionKey;
        public IntPtr CompletionPort;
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
    static extern bool ConvertSidToStringSidW(IntPtr pSid, out IntPtr ptrSid);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool ConvertStringSidToSidW(string stringSid, out IntPtr pSid);

    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool OpenProcessToken(IntPtr ProcessHandle, uint DesiredAccess, out IntPtr TokenHandle);

    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool GetTokenInformation(IntPtr TokenHandle, int TokenInformationClass, IntPtr TokenInformation, uint TokenInformationLength, out uint ReturnLength);

    [DllImport("advapi32.dll")]
    static extern bool EqualSid(IntPtr pSid1, IntPtr pSid2);

    [DllImport("kernel32.dll")]
    static extern IntPtr LocalFree(IntPtr hMem);

    [DllImport("kernel32.dll")]
    static extern uint SetErrorMode(uint uMode);

    [DllImport("kernel32.dll")]
    static extern uint GetOEMCP();

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CreatePipe(out IntPtr hReadPipe, out IntPtr hWritePipe, ref SECURITY_ATTRIBUTES lpPipeAttributes, uint nSize);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetHandleInformation(IntPtr hObject, uint dwMask, uint dwFlags);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool InitializeProcThreadAttributeList(IntPtr lpAttributeList, int dwAttributeCount, int dwFlags, ref IntPtr lpSize);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool UpdateProcThreadAttribute(IntPtr lpAttributeList, uint dwFlags, IntPtr Attribute, IntPtr lpValue, IntPtr cbSize, IntPtr lpPreviousValue, IntPtr lpReturnSize);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern void DeleteProcThreadAttributeList(IntPtr lpAttributeList);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcessW(
        string lpApplicationName, string lpCommandLine, IntPtr lpProcessAttributes, IntPtr lpThreadAttributes,
        [MarshalAs(UnmanagedType.Bool)] bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment, string lpCurrentDirectory,
        ref STARTUPINFOEX lpStartupInfo, out PROCESS_INFORMATION lpProcessInformation);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateJobObjectW(IntPtr lpJobAttributes, string lpName);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr hJob, int infoClass, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION info, uint len);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr hJob, int infoClass, ref JOBOBJECT_BASIC_UI_RESTRICTIONS info, uint len);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr hJob, int infoClass, ref JOBOBJECT_ASSOCIATE_COMPLETION_PORT info, uint len);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool QueryInformationJobObject(IntPtr hJob, int infoClass, out JOBOBJECT_EXTENDED_LIMIT_INFORMATION info, uint len, out uint retLen);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool QueryInformationJobObject(IntPtr hJob, int infoClass, out JOBOBJECT_BASIC_ACCOUNTING_INFORMATION info, uint len, out uint retLen);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateJobObject(IntPtr hJob, uint uExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr CreateIoCompletionPort(IntPtr FileHandle, IntPtr ExistingCompletionPort, UIntPtr CompletionKey, uint NumberOfConcurrentThreads);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetQueuedCompletionStatus(IntPtr CompletionPort, out uint lpNumberOfBytesTransferred, out UIntPtr lpCompletionKey, out IntPtr lpOverlapped, uint dwMilliseconds);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool PostQueuedCompletionStatus(IntPtr CompletionPort, uint dwNumberOfBytesTransferred, UIntPtr dwCompletionKey, IntPtr lpOverlapped);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint ResumeThread(IntPtr hThread);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr OpenProcess(uint dwDesiredAccess, [MarshalAs(UnmanagedType.Bool)] bool bInheritHandle, uint dwProcessId);

    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr hObject);

    [StructLayout(LayoutKind.Sequential)]
    struct FILE_ATTRIBUTE_TAG_INFO { public uint Attributes, ReparseTag; }

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandleEx(IntPtr handle, int infoClass, out FILE_ATTRIBUTE_TAG_INFO info, uint size);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetFileInformationByHandle(IntPtr handle, int infoClass, ref uint info, uint size);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateFileW(
        string lpFileName, uint dwDesiredAccess, uint dwShareMode, IntPtr lpSecurityAttributes,
        uint dwCreationDisposition, uint dwFlagsAndAttributes, IntPtr hTemplateFile);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern uint GetFinalPathNameByHandleW(IntPtr hFile, StringBuilder lpszFilePath, uint cchFilePath, uint dwFlags);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateDirectoryW(string path, IntPtr securityAttributes);

    static JavaScriptSerializer MakeJson()
    {
        return new JavaScriptSerializer { MaxJsonLength = 64 * 1024 * 1024 };
    }

    static string GetStr(Dictionary<string, object> d, string key, string defVal)
    {
        object v;
        if (d != null && d.TryGetValue(key, out v) && v != null) return Convert.ToString(v);
        return defVal;
    }

    static int GetInt(Dictionary<string, object> d, string key, int defVal)
    {
        object v;
        if (d != null && d.TryGetValue(key, out v) && v != null) return Convert.ToInt32(v);
        return defVal;
    }

    static bool GetBool(Dictionary<string, object> d, string key, bool defVal)
    {
        object v;
        if (d != null && d.TryGetValue(key, out v) && v != null) return Convert.ToBoolean(v);
        return defVal;
    }

    static List<string> GetStrList(Dictionary<string, object> d, string key)
    {
        var list = new List<string>();
        object v;
        if (d == null || !d.TryGetValue(key, out v) || v == null) return list;
        var arr = v as System.Collections.IEnumerable;
        if (arr == null || v is string) return list;
        foreach (var item in arr)
        {
            if (item != null) list.Add(Convert.ToString(item));
        }
        return list;
    }

    static void ValidateProfileName(string profileName)
    {
        if (string.IsNullOrWhiteSpace(profileName))
            throw new ArgumentException("profileName is required.");
        if (!profileName.StartsWith(ProfilePrefix, StringComparison.OrdinalIgnoreCase))
            throw new ArgumentException("profileName must start with '" + ProfilePrefix + "'.");
        if (profileName.Length > 64)
            throw new ArgumentException("profileName must be <= 64 characters.");
        foreach (char c in profileName)
        {
            if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '.' || c == '-' || c == '_'))
                throw new ArgumentException("profileName contains illegal character: " + c);
        }
    }

    static string SidToString(IntPtr pSid)
    {
        IntPtr ptr;
        if (!ConvertSidToStringSidW(pSid, out ptr))
            throw new Exception("ConvertSidToStringSidW failed err=" + Marshal.GetLastWin32Error());
        try { return Marshal.PtrToStringUni(ptr); }
        finally { LocalFree(ptr); }
    }

    static bool AppContainerProfileExists(string sidStr)
    {
        using (var hkcu64 = RegistryKey.OpenBaseKey(RegistryHive.CurrentUser, RegistryView.Registry64))
        using (var mappings = hkcu64.OpenSubKey(AppContainerMappingsKey, false))
        {
            if (mappings == null) return false;
            using (var sub = mappings.OpenSubKey(sidStr, false))
            {
                return sub != null;
            }
        }
    }

    static string NormalizeFinalPath(string path)
    {
        if (string.IsNullOrEmpty(path)) return "";
        if (path.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase))
            path = @"\\" + path.Substring(8);
        else if (path.StartsWith(@"\\?\", StringComparison.Ordinal))
            path = path.Substring(4);
        return path.TrimEnd('\\');
    }

    static string GetCanonicalPathForHandle(IntPtr hFile)
    {
        var sb = new StringBuilder(1024);
        uint len = GetFinalPathNameByHandleW(hFile, sb, (uint)sb.Capacity, VOLUME_NAME_DOS);
        if (len == 0)
            throw new Exception("GetFinalPathNameByHandleW failed err=" + Marshal.GetLastWin32Error());
        if (len >= sb.Capacity)
        {
            sb = new StringBuilder((int)len + 4);
            len = GetFinalPathNameByHandleW(hFile, sb, (uint)sb.Capacity, VOLUME_NAME_DOS);
            if (len == 0)
                throw new Exception("GetFinalPathNameByHandleW retry failed err=" + Marshal.GetLastWin32Error());
        }
        return NormalizeFinalPath(sb.ToString());
    }

    static bool IsPathEqualOrChild(string candidate, string root)
    {
        string c = NormalizeFinalPath(candidate);
        string r = NormalizeFinalPath(root);
        if (string.Equals(c, r, StringComparison.Ordinal)) return true;
        return c.StartsWith(r + "\\", StringComparison.Ordinal);
    }

    const uint FileReadAttributes = 0x80;
    const uint FileDelete = 0x10000;
    const uint OpenReparsePoint = 0x00200000;

    static uint AttributesByHandle(IntPtr handle)
    {
        FILE_ATTRIBUTE_TAG_INFO info;
        if (!GetFileInformationByHandleEx(handle, 9, out info, (uint)Marshal.SizeOf(typeof(FILE_ATTRIBUTE_TAG_INFO))))
            throw new IOException("GetFileInformationByHandleEx failed err=" + Marshal.GetLastWin32Error());
        return info.Attributes;
    }

    static IntPtr OpenPathEntry(string path, uint access)
    {
        // Deny write and delete sharing so the checked entry cannot be renamed
        // or converted to a reparse point while descendants are being accessed.
        IntPtr handle = CreateFileW(path, access, FILE_SHARE_READ, IntPtr.Zero, OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | OpenReparsePoint, IntPtr.Zero);
        if (handle != INVALID_HANDLE_VALUE && handle != IntPtr.Zero) return handle;
        int error = Marshal.GetLastWin32Error();
        if (error == 2 || error == 3)
            throw new FileNotFoundException("Path entry is missing: " + path);
        throw new IOException("Unable to open path entry '" + path + "' err=" + error);
    }

    sealed class DirectoryPins : IDisposable
    {
        readonly List<IntPtr> handles = new List<IntPtr>();

        public string Open(string path)
        {
            string full = Path.GetFullPath(path);
            string root = Path.GetPathRoot(full);
            if (root.Length != 3 || root[1] != ':')
                throw new ArgumentException("Expected a local drive path: " + full);

            string current = root;
            IntPtr handle = OpenDirectory(current);
            foreach (string part in full.Substring(root.Length).Split(new[] { '\\' }, StringSplitOptions.RemoveEmptyEntries))
            {
                current = Path.Combine(current, part);
                handle = OpenDirectory(current);
            }
            return GetCanonicalPathForHandle(handle);
        }

        IntPtr OpenDirectory(string path)
        {
            IntPtr handle = OpenPathEntry(path, GENERIC_READ);
            handles.Add(handle);
            uint attributes = AttributesByHandle(handle);
            if ((attributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 || (attributes & (uint)FileAttributes.Directory) == 0)
                throw new UnauthorizedAccessException("Expected a regular directory: " + path);
            return handle;
        }

        public void Dispose()
        {
            for (int index = handles.Count - 1; index >= 0; index--)
                CloseHandle(handles[index]);
            handles.Clear();
        }
    }

    static void SafeDeleteRecursive(string targetPath)
    {
        string full = Path.GetFullPath(targetPath).TrimEnd('\\');
        if (full.Length <= 2)
            throw new ArgumentException("Refusing to delete a drive root: " + targetPath);
        using (var pins = new DirectoryPins())
        {
            string parent;
            try { parent = pins.Open(Path.GetDirectoryName(full)); }
            catch (FileNotFoundException) { return; }
            DeletePinnedEntry(Path.Combine(parent, Path.GetFileName(full)));
        }
    }

    static void DeletePinnedEntry(string path)
    {
        IntPtr handle;
        try { handle = OpenPathEntry(path, FileReadAttributes | FileDelete); }
        catch (FileNotFoundException) { return; }
        try
        {
            uint attributes = AttributesByHandle(handle);
            if ((attributes & FILE_ATTRIBUTE_REPARSE_POINT) == 0 && (attributes & (uint)FileAttributes.Directory) != 0)
            {
                foreach (string entry in Directory.GetFileSystemEntries(path))
                    DeletePinnedEntry(entry);
            }

            // Deletion applies to this open entry, including a link itself.
            // Ignore read-only without changing metadata shared with other hard links.
            uint disposition = 0x11; // FILE_DISPOSITION_FLAG_DELETE | FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE
            if (!SetFileInformationByHandle(handle, 21, ref disposition, sizeof(uint)))
                throw new IOException("Unable to delete path entry '" + path + "' err=" + Marshal.GetLastWin32Error());
        }
        finally { CloseHandle(handle); }
    }

    static void ApplyStrictSandboxAcl(string sandboxDir, SecurityIdentifier acSid)
    {
        var ds = new DirectorySecurity();
        // Disable inheritance and purge ALL inherited ACEs (no Users, no ALL APPLICATION PACKAGES).
        ds.SetAccessRuleProtection(true, false);

        var inheritFlags = InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit;
        ds.AddAccessRule(new FileSystemAccessRule(
            new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null),
            FileSystemRights.FullControl, inheritFlags, PropagationFlags.None, AccessControlType.Allow));
        ds.AddAccessRule(new FileSystemAccessRule(
            new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null),
            FileSystemRights.FullControl, inheritFlags, PropagationFlags.None, AccessControlType.Allow));

        using (var curIdentity = WindowsIdentity.GetCurrent())
        {
            if (curIdentity != null && curIdentity.User != null)
            {
                ds.AddAccessRule(new FileSystemAccessRule(
                    curIdentity.User,
                    FileSystemRights.FullControl, inheritFlags, PropagationFlags.None, AccessControlType.Allow));
            }
        }

        // Grant ONLY this specific AppContainer SID Modify + ReadAndExecute inside sandboxDir.
        ds.AddAccessRule(new FileSystemAccessRule(
            acSid,
            FileSystemRights.Modify | FileSystemRights.ReadAndExecute,
            inheritFlags, PropagationFlags.None, AccessControlType.Allow));

        Directory.SetAccessControl(sandboxDir, ds);
    }

    static void ConfigureLoopbackExemption(string sidStr, bool add)
    {
        string sysRoot = Environment.GetEnvironmentVariable("SystemRoot") ?? @"C:\Windows";
        string toolPath = Path.Combine(sysRoot, "System32", "CheckNetIsolation.exe");
        string flag = add ? "-a" : "-d";
        var psi = new ProcessStartInfo(toolPath, "LoopbackExempt " + flag + " -p=" + sidStr)
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        using (var p = Process.Start(psi))
        {
            if (p == null) throw new Exception("Failed to launch CheckNetIsolation.exe");
            string stdout = p.StandardOutput.ReadToEnd();
            string stderr = p.StandardError.ReadToEnd();
            if (!p.WaitForExit(10000))
            {
                try { p.Kill(); } catch { }
                throw new Exception("CheckNetIsolation timed out.");
            }
            if (add && p.ExitCode != 0)
            {
                throw new Exception("CheckNetIsolation LoopbackExempt -a failed (exit=" + p.ExitCode + "): " + (stdout + " " + stderr).Trim());
            }
        }
    }

    static IntPtr BuildCapabilityArray(bool allowNetwork, out IntPtr capSidToLocalFree, out uint capCount)
    {
        capSidToLocalFree = IntPtr.Zero;
        capCount = 0;
        if (!allowNetwork) return IntPtr.Zero;

        IntPtr inetSid;
        if (!ConvertStringSidToSidW(InternetClientCapabilitySid, out inetSid) || inetSid == IntPtr.Zero)
            throw new Exception("ConvertStringSidToSidW(internetClient) failed err=" + Marshal.GetLastWin32Error());

        capSidToLocalFree = inetSid;
        var sa = new SID_AND_ATTRIBUTES { Sid = inetSid, Attributes = SE_GROUP_ENABLED };
        IntPtr arrPtr = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(SID_AND_ATTRIBUTES)));
        Marshal.StructureToPtr(sa, arrPtr, false);
        capCount = 1;
        return arrPtr;
    }

    static IntPtr BuildSanitizedEnvironmentBlock(string sandboxDir, Dictionary<string, object> extraEnv)
    {
        string sysRoot = Environment.GetEnvironmentVariable("SystemRoot") ?? @"C:\Windows";
        string sysDrive = Environment.GetEnvironmentVariable("SystemDrive") ?? "C:";
        string tmpDir = Path.Combine(sandboxDir, "tmp");
        string profileDir = Path.Combine(sandboxDir, "profile");
        string localAppData = Path.Combine(profileDir, "AppData", "Local");
        string roamingAppData = Path.Combine(profileDir, "AppData", "Roaming");
        string homeDrive = Path.GetPathRoot(profileDir).TrimEnd('\\');
        string homePath = profileDir.Length > homeDrive.Length ? profileDir.Substring(homeDrive.Length) : @"\";

        var env = new SortedDictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        env["SystemRoot"] = sysRoot;
        env["windir"] = sysRoot;
        env["SystemDrive"] = sysDrive;
        env["ComSpec"] = Path.Combine(sysRoot, "System32", "cmd.exe");
        env["OS"] = "Windows_NT";
        env["PROCESSOR_ARCHITECTURE"] = Environment.GetEnvironmentVariable("PROCESSOR_ARCHITECTURE") ?? "AMD64";
        env["NUMBER_OF_PROCESSORS"] = Environment.GetEnvironmentVariable("NUMBER_OF_PROCESSORS") ?? "4";
        env["PATHEXT"] = ".COM;.EXE;.BAT;.CMD";
        env["PATH"] = Path.Combine(sysRoot, "System32") + ";" + sysRoot + ";" + Path.Combine(sysRoot, "System32", "Wbem");
        env["TEMP"] = tmpDir;
        env["TMP"] = tmpDir;
        env["USERPROFILE"] = profileDir;
        env["HOME"] = profileDir;
        env["HOMEDRIVE"] = homeDrive;
        env["HOMEPATH"] = homePath;
        env["LOCALAPPDATA"] = localAppData;
        env["APPDATA"] = roamingAppData;
        env["USERNAME"] = "AgySandbox";
        env["AGY_SANDBOX"] = "1";

        if (extraEnv != null)
        {
            foreach (var kv in extraEnv)
            {
                if (string.IsNullOrWhiteSpace(kv.Key) || kv.Key.IndexOf('=') >= 0 || kv.Key.IndexOf('\0') >= 0)
                    continue;
                string val = kv.Value == null ? "" : Convert.ToString(kv.Value);
                if (val.IndexOf('\0') >= 0) continue;
                env[kv.Key] = val;
            }
        }

        var sb = new StringBuilder();
        foreach (var kv in env)
        {
            sb.Append(kv.Key).Append('=').Append(kv.Value).Append('\0');
        }
        sb.Append('\0');

        byte[] bytes = Encoding.Unicode.GetBytes(sb.ToString());
        IntPtr ptr = Marshal.AllocHGlobal(bytes.Length);
        Marshal.Copy(bytes, 0, ptr, bytes.Length);
        return ptr;
    }

    static void VerifyChildTokenIsAppContainer(IntPtr hProcess, IntPtr expectedAcSid)
    {
        IntPtr hToken = IntPtr.Zero;
        if (!OpenProcessToken(hProcess, TOKEN_QUERY, out hToken) || hToken == IntPtr.Zero)
            throw new Exception("OpenProcessToken failed err=" + Marshal.GetLastWin32Error());
        try
        {
            uint retLen;
            IntPtr pIsAc = Marshal.AllocHGlobal(4);
            try
            {
                if (!GetTokenInformation(hToken, TokenIsAppContainer, pIsAc, 4, out retLen))
                    throw new Exception("GetTokenInformation(TokenIsAppContainer) failed err=" + Marshal.GetLastWin32Error());
                int isAc = Marshal.ReadInt32(pIsAc);
                if (isAc == 0)
                    throw new Exception("SECURITY INVARIANT VIOLATED: spawned child token is NOT AppContainer!");
            }
            finally { Marshal.FreeHGlobal(pIsAc); }

            uint needLen = 0;
            GetTokenInformation(hToken, TokenAppContainerSid, IntPtr.Zero, 0, out needLen);
            if (needLen == 0)
                throw new Exception("GetTokenInformation(TokenAppContainerSid) length query failed err=" + Marshal.GetLastWin32Error());
            IntPtr pBuf = Marshal.AllocHGlobal((int)needLen);
            try
            {
                if (!GetTokenInformation(hToken, TokenAppContainerSid, pBuf, needLen, out retLen))
                    throw new Exception("GetTokenInformation(TokenAppContainerSid) failed err=" + Marshal.GetLastWin32Error());
                IntPtr actualSid = Marshal.ReadIntPtr(pBuf);
                if (actualSid == IntPtr.Zero || !EqualSid(actualSid, expectedAcSid))
                    throw new Exception("SECURITY INVARIANT VIOLATED: child TokenAppContainerSid does not match expected profile SID!");
            }
            finally { Marshal.FreeHGlobal(pBuf); }
        }
        finally
        {
            CloseHandle(hToken);
        }
    }

    // M1 console decoding: handles UTF-8 vs Windows OEM CP936/GBK per line cleanly.
    static Encoding GetConsoleFallbackEncoding()
    {
        try { return Encoding.GetEncoding((int)GetOEMCP()); }
        catch { return Encoding.Default; }
    }

    static string DecodeConsoleLine(byte[] data, int offset, int count, Encoding oemEncoding, bool isCjkOem)
    {
        if (count <= 0) return "";
        bool hasHighByte = false;
        for (int i = offset; i < offset + count; i++)
        {
            if (data[i] >= 0x80) { hasHighByte = true; break; }
        }
        if (!hasHighByte) return Encoding.ASCII.GetString(data, offset, count);

        var strictUtf8 = new UTF8Encoding(false, true);
        try
        {
            string s = strictUtf8.GetString(data, offset, count);
            if (!isCjkOem) return s;
            for (int i = 0; i < s.Length; i++)
            {
                if (s[i] >= 0x0800) return s;
            }
            return oemEncoding.GetString(data, offset, count);
        }
        catch (DecoderFallbackException)
        {
            return oemEncoding.GetString(data, offset, count);
        }
    }

    static string DecodeConsoleBytes(byte[] data)
    {
        if (data == null || data.Length == 0) return "";
        if (data.Length >= 3 && data[0] == 0xEF && data[1] == 0xBB && data[2] == 0xBF)
            return Encoding.UTF8.GetString(data, 3, data.Length - 3);

        uint oemCp = GetOEMCP();
        if (oemCp == 65001) return Encoding.UTF8.GetString(data);
        bool isCjkOem = (oemCp == 936 || oemCp == 950 || oemCp == 932 || oemCp == 949);
        Encoding oem = GetConsoleFallbackEncoding();

        var sb = new StringBuilder(data.Length);
        int start = 0;
        for (int i = 0; i < data.Length; i++)
        {
            if (data[i] == (byte)'\n')
            {
                sb.Append(DecodeConsoleLine(data, start, i - start + 1, oem, isCjkOem));
                start = i + 1;
            }
        }
        if (start < data.Length)
            sb.Append(DecodeConsoleLine(data, start, data.Length - start, oem, isCjkOem));
        return sb.ToString();
    }

    class BoundedDrainResult
    {
        public readonly MemoryStream Buffer = new MemoryStream();
        public bool Truncated;
        public long TotalBytesRead;
    }

    static Thread StartPipeDrain(IntPtr hReadPipe, int maxCaptureBytes, BoundedDrainResult target)
    {
        var t = new Thread(() =>
        {
            using (var sfh = new SafeFileHandle(hReadPipe, true))
            using (var fs = new FileStream(sfh, FileAccess.Read, 4096, false))
            {
                byte[] buf = new byte[8192];
                try
                {
                    int n;
                    while ((n = fs.Read(buf, 0, buf.Length)) > 0)
                    {
                        target.TotalBytesRead += n;
                        int remaining = maxCaptureBytes - (int)target.Buffer.Length;
                        if (remaining > 0)
                        {
                            int toWrite = Math.Min(n, remaining);
                            target.Buffer.Write(buf, 0, toWrite);
                            if (toWrite < n) target.Truncated = true;
                        }
                        else
                        {
                            target.Truncated = true;
                        }
                    }
                }
                catch { }
            }
        });
        t.IsBackground = true;
        t.Start();
        return t;
    }

    static bool IsRuntimeIncompatibilityCode(uint code)
    {
        return code == STATUS_DLL_INIT_FAILED || code == HRESULT_DLL_INIT_FAILED;
    }

    static Mutex AcquireLifecycleMutex(int timeoutMs)
    {
        var m = new Mutex(false, LifecycleMutexName);
        bool acquired = false;
        try
        {
            try { acquired = m.WaitOne(timeoutMs); }
            catch (AbandonedMutexException) { acquired = true; }
            if (!acquired)
                throw new TimeoutException("Timed out waiting for sandbox lifecycle mutex.");
            return m;
        }
        catch
        {
            m.Dispose();
            throw;
        }
    }

    static Dictionary<string, object> DoProvision(Dictionary<string, object> cfg)
    {
        using (var lifecycleMutex = AcquireLifecycleMutex(15000))
        try
        {
            return DoProvisionLocked(cfg);
        }
        finally
        {
            try { lifecycleMutex.ReleaseMutex(); } catch { }
        }
    }

    static Dictionary<string, object> DoProvisionLocked(Dictionary<string, object> cfg)
    {
        var sw = Stopwatch.StartNew();
        string profileName = GetStr(cfg, "profileName", "");
        ValidateProfileName(profileName);
        string sandboxDir = Path.GetFullPath(GetStr(cfg, "sandboxDir", ""));
        if (string.IsNullOrWhiteSpace(sandboxDir))
            throw new ArgumentException("sandboxDir is required.");
        string displayName = GetStr(cfg, "displayName", "AGY Sandbox " + profileName);
        bool allowNetwork = GetBool(cfg, "allowNetwork", false);
        bool allowLoopback = GetBool(cfg, "allowLoopback", false);

        IntPtr pSid = IntPtr.Zero;
        IntPtr capSid = IntPtr.Zero;
        IntPtr capArr = IntPtr.Zero;
        try
        {
            uint capCount;
            capArr = BuildCapabilityArray(allowNetwork, out capSid, out capCount);

            var swProf = Stopwatch.StartNew();
            int hr = CreateAppContainerProfile(profileName, displayName, "Antigravity M2 isolated AppContainer", capArr, capCount, out pSid);
            if (hr == unchecked((int)0x800700B7))
            {
                // Recreate cleanly so capability policy always matches current request.
                DeleteAppContainerProfile(profileName);
                hr = CreateAppContainerProfile(profileName, displayName, "Antigravity M2 isolated AppContainer", capArr, capCount, out pSid);
            }
            if (hr != 0 || pSid == IntPtr.Zero)
                throw new Exception("CreateAppContainerProfile failed hr=0x" + hr.ToString("X8"));
            double profileCreateMs = Math.Round(swProf.Elapsed.TotalMilliseconds, 2);

            string sidStr = SidToString(pSid);
            var acSid = new SecurityIdentifier(sidStr);

            using (var pins = new DirectoryPins())
            {
                string parent = pins.Open(Path.GetDirectoryName(sandboxDir));
                sandboxDir = Path.Combine(parent, Path.GetFileName(sandboxDir));
                // Provisioning owns a fresh generation. Refuse to reset an existing entry.
                if (!CreateDirectoryW(sandboxDir, IntPtr.Zero))
                    throw new IOException("Unable to create sandbox directory err=" + Marshal.GetLastWin32Error());
                pins.Open(sandboxDir);
                ApplyStrictSandboxAcl(sandboxDir, acSid);

                // Create standard subdirectories after sealing the parent DACL.
                Directory.CreateDirectory(Path.Combine(sandboxDir, "workspace"));
                Directory.CreateDirectory(Path.Combine(sandboxDir, "tmp"));
                Directory.CreateDirectory(Path.Combine(sandboxDir, "profile", "AppData", "Local"));
                Directory.CreateDirectory(Path.Combine(sandboxDir, "profile", "AppData", "Roaming"));
            }

            string workspaceDir = Path.Combine(sandboxDir, "workspace");

            if (allowLoopback)
            {
                ConfigureLoopbackExemption(sidStr, true);
            }

            return new Dictionary<string, object>
            {
                { "ok", true },
                { "profileName", profileName },
                { "appContainerSid", sidStr },
                { "sandboxDir", sandboxDir },
                { "workspaceDir", workspaceDir },
                { "allowNetwork", allowNetwork },
                { "allowLoopback", allowLoopback },
                { "profileCreateMs", profileCreateMs },
                { "elapsedMs", Math.Round(sw.Elapsed.TotalMilliseconds, 2) }
            };
        }
        finally
        {
            if (capArr != IntPtr.Zero) Marshal.FreeHGlobal(capArr);
            if (capSid != IntPtr.Zero) LocalFree(capSid);
            if (pSid != IntPtr.Zero) FreeSid(pSid);
        }
    }

    static Dictionary<string, object> DoExec(Dictionary<string, object> cfg)
    {
        var sw = Stopwatch.StartNew();
        string profileName = GetStr(cfg, "profileName", "");
        ValidateProfileName(profileName);
        string sandboxDir = Path.GetFullPath(GetStr(cfg, "sandboxDir", ""));
        string workspaceDir = Path.Combine(sandboxDir, "workspace");
        string command = GetStr(cfg, "command", "");
        string directExe = GetStr(cfg, "executable", "");
        string directArgs = GetStr(cfg, "arguments", "");
        if (string.IsNullOrWhiteSpace(command) && string.IsNullOrWhiteSpace(directExe))
            throw new ArgumentException("command or executable is required.");

        string workingDirReq = GetStr(cfg, "workingDir", "");
        int timeoutMs = Math.Max(50, GetInt(cfg, "timeoutMs", 15000));
        int memoryLimitMb = Math.Max(32, GetInt(cfg, "memoryLimitMb", 512));
        int maxProcesses = Math.Max(2, GetInt(cfg, "maxProcesses", 32));
        int maxOutputBytes = Math.Max(4096, GetInt(cfg, "maxOutputBytes", 2 * 1024 * 1024));
        bool allowNetwork = GetBool(cfg, "allowNetwork", false);

        Dictionary<string, object> extraEnv = null;
        object extraEnvObj;
        if (cfg.TryGetValue("extraEnv", out extraEnvObj))
            extraEnv = extraEnvObj as Dictionary<string, object>;

        // Verify profile exists before launching anything (fail-closed).
        IntPtr pSid = IntPtr.Zero;
        int hrDerive = DeriveAppContainerSidFromAppContainerName(profileName, out pSid);
        if (hrDerive != 0 || pSid == IntPtr.Zero)
            throw new Exception("DeriveAppContainerSidFromAppContainerName failed hr=0x" + hrDerive.ToString("X8"));

        IntPtr capSid = IntPtr.Zero;
        IntPtr capArr = IntPtr.Zero;
        IntPtr envBlock = IntPtr.Zero;
        IntPtr hJob = IntPtr.Zero;
        IntPtr hIocp = IntPtr.Zero;
        var directoryPins = new DirectoryPins();
        IntPtr hStdinRead = IntPtr.Zero, hStdinWrite = IntPtr.Zero;
        IntPtr hStdoutRead = IntPtr.Zero, hStdoutWrite = IntPtr.Zero;
        IntPtr hStderrRead = IntPtr.Zero, hStderrWrite = IntPtr.Zero;
        IntPtr scPtr = IntPtr.Zero;
        IntPtr handleListPtr = IntPtr.Zero;
        IntPtr jobListPtr = IntPtr.Zero;
        IntPtr attrList = IntPtr.Zero;
        Thread iocpThread = null;
        bool stdoutOwnedByDrain = false;
        bool stderrOwnedByDrain = false;

        try
        {
            string sidStr = SidToString(pSid);
            if (!AppContainerProfileExists(sidStr))
                throw new InvalidOperationException("AppContainer profile does not exist: " + profileName + " (" + sidStr + ")");

            // Validate & pin working directory strictly inside sandbox workspace (no reparse point escape).
            string targetWorkDir = string.IsNullOrWhiteSpace(workingDirReq)
                ? workspaceDir
                : (Path.IsPathRooted(workingDirReq) ? Path.GetFullPath(workingDirReq) : Path.GetFullPath(Path.Combine(workspaceDir, workingDirReq)));

            string canonWorkspace = directoryPins.Open(workspaceDir);
            string canonWorkDir = directoryPins.Open(targetWorkDir);
            if (!IsPathEqualOrChild(canonWorkDir, canonWorkspace))
                throw new UnauthorizedAccessException("workingDir resolves outside sandbox workspace: " + canonWorkDir);

            // Create Win32 JobObject + IOCP before spawning child.
            hJob = CreateJobObjectW(IntPtr.Zero, null);
            if (hJob == IntPtr.Zero)
                throw new Exception("CreateJobObjectW failed err=" + Marshal.GetLastWin32Error());

            var jinfo = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
            jinfo.BasicLimitInformation.LimitFlags =
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE |
                JOB_OBJECT_LIMIT_JOB_MEMORY |
                JOB_OBJECT_LIMIT_ACTIVE_PROCESS |
                JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION;
            jinfo.BasicLimitInformation.ActiveProcessLimit = (uint)maxProcesses;
            jinfo.JobMemoryLimit = (UIntPtr)((ulong)memoryLimitMb * 1024UL * 1024UL);
            if (!SetInformationJobObject(hJob, JobObjectExtendedLimitInformation, ref jinfo, (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION))))
                throw new Exception("SetInformationJobObject(ExtendedLimit) failed err=" + Marshal.GetLastWin32Error());

            // Best-effort UI restrictions (may be rejected if host already nested us in a stricter outer job).
            var uiInfo = new JOBOBJECT_BASIC_UI_RESTRICTIONS
            {
                UIRestrictionsClass =
                    JOB_OBJECT_UILIMIT_READCLIPBOARD |
                    JOB_OBJECT_UILIMIT_WRITECLIPBOARD |
                    JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS |
                    JOB_OBJECT_UILIMIT_DISPLAYSETTINGS |
                    JOB_OBJECT_UILIMIT_DESKTOP |
                    JOB_OBJECT_UILIMIT_EXITWINDOWS
            };
            SetInformationJobObject(hJob, JobObjectBasicUIRestrictions, ref uiInfo, (uint)Marshal.SizeOf(typeof(JOBOBJECT_BASIC_UI_RESTRICTIONS)));

            hIocp = CreateIoCompletionPort(INVALID_HANDLE_VALUE, IntPtr.Zero, UIntPtr.Zero, 1);
            if (hIocp == IntPtr.Zero)
                throw new Exception("CreateIoCompletionPort failed err=" + Marshal.GetLastWin32Error());

            var assoc = new JOBOBJECT_ASSOCIATE_COMPLETION_PORT
            {
                CompletionKey = hJob,
                CompletionPort = hIocp
            };
            if (!SetInformationJobObject(hJob, JobObjectAssociateCompletionPortInformation, ref assoc, (uint)Marshal.SizeOf(typeof(JOBOBJECT_ASSOCIATE_COMPLETION_PORT))))
                throw new Exception("SetInformationJobObject(AssociateCompletionPort) failed err=" + Marshal.GetLastWin32Error());

            bool memoryLimitExceeded = false;
            bool processLimitExceeded = false;
            int abnormalExitCount = 0;
            uint observedAbnormalCode = 0;
            var activeZeroEvent = new ManualResetEventSlim(false);
            IntPtr jobForWatcher = hJob;
            IntPtr iocpForWatcher = hIocp;

            iocpThread = new Thread(() =>
            {
                while (true)
                {
                    uint msgId;
                    UIntPtr compKey;
                    IntPtr overlapped;
                    if (!GetQueuedCompletionStatus(iocpForWatcher, out msgId, out compKey, out overlapped, INFINITE))
                        break;
                    if (compKey == (UIntPtr)(ulong)IOCP_STOP_KEY.ToInt64())
                        break;

                    if (msgId == JOB_OBJECT_MSG_JOB_MEMORY_LIMIT || msgId == JOB_OBJECT_MSG_PROCESS_MEMORY_LIMIT)
                    {
                        memoryLimitExceeded = true;
                        TerminateJobObject(jobForWatcher, STATUS_NO_MEMORY);
                    }
                    else if (msgId == JOB_OBJECT_MSG_ACTIVE_PROCESS_LIMIT)
                    {
                        processLimitExceeded = true;
                        TerminateJobObject(jobForWatcher, STATUS_QUOTA_EXCEEDED);
                    }
                    else if (msgId == JOB_OBJECT_MSG_ABNORMAL_EXIT_PROCESS)
                    {
                        Interlocked.Increment(ref abnormalExitCount);
                        uint abPid = (uint)(overlapped.ToInt64() & 0xFFFFFFFFL);
                        if (abPid != 0)
                        {
                            IntPtr hp = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, abPid);
                            if (hp != IntPtr.Zero)
                            {
                                try
                                {
                                    uint code;
                                    if (GetExitCodeProcess(hp, out code) && IsRuntimeIncompatibilityCode(code))
                                        observedAbnormalCode = code;
                                }
                                finally { CloseHandle(hp); }
                            }
                        }
                    }
                    else if (msgId == JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO)
                    {
                        activeZeroEvent.Set();
                    }
                }
            });
            iocpThread.IsBackground = true;
            iocpThread.Start();

            // Create inheritable anonymous pipes for stdin (immediate EOF), stdout, stderr.
            var saPipe = new SECURITY_ATTRIBUTES { nLength = Marshal.SizeOf(typeof(SECURITY_ATTRIBUTES)), bInheritHandle = true };
            if (!CreatePipe(out hStdinRead, out hStdinWrite, ref saPipe, 0))
                throw new Exception("CreatePipe(stdin) failed err=" + Marshal.GetLastWin32Error());
            if (!CreatePipe(out hStdoutRead, out hStdoutWrite, ref saPipe, 0))
                throw new Exception("CreatePipe(stdout) failed err=" + Marshal.GetLastWin32Error());
            if (!CreatePipe(out hStderrRead, out hStderrWrite, ref saPipe, 0))
                throw new Exception("CreatePipe(stderr) failed err=" + Marshal.GetLastWin32Error());

            // Parent ends MUST NOT be inherited.
            SetHandleInformation(hStdinWrite, HANDLE_FLAG_INHERIT, 0);
            SetHandleInformation(hStdoutRead, HANDLE_FLAG_INHERIT, 0);
            SetHandleInformation(hStderrRead, HANDLE_FLAG_INHERIT, 0);

            uint capCount;
            capArr = BuildCapabilityArray(allowNetwork, out capSid, out capCount);
            var sc = new SECURITY_CAPABILITIES
            {
                AppContainerSid = pSid,
                Capabilities = capArr,
                CapabilityCount = capCount,
                Reserved = 0
            };
            scPtr = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(SECURITY_CAPABILITIES)));
            Marshal.StructureToPtr(sc, scPtr, false);

            // Explicit handle inheritance whitelist: ONLY child stdin/stdout/stderr pipes.
            IntPtr[] childHandles = new[] { hStdinRead, hStdoutWrite, hStderrWrite };
            int handleListBytes = IntPtr.Size * childHandles.Length;
            handleListPtr = Marshal.AllocHGlobal(handleListBytes);
            for (int i = 0; i < childHandles.Length; i++)
                Marshal.WriteIntPtr(handleListPtr, i * IntPtr.Size, childHandles[i]);

            IntPtr listSize = IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero, 3, 0, ref listSize);
            attrList = Marshal.AllocHGlobal(listSize);
            if (!InitializeProcThreadAttributeList(attrList, 3, 0, ref listSize))
                throw new Exception("InitializeProcThreadAttributeList failed err=" + Marshal.GetLastWin32Error());
            if (!UpdateProcThreadAttribute(attrList, 0, (IntPtr)PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                scPtr, (IntPtr)Marshal.SizeOf(typeof(SECURITY_CAPABILITIES)), IntPtr.Zero, IntPtr.Zero))
                throw new Exception("UpdateProcThreadAttribute(SECURITY_CAPABILITIES) failed err=" + Marshal.GetLastWin32Error());
            if (!UpdateProcThreadAttribute(attrList, 0, (IntPtr)PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                handleListPtr, (IntPtr)handleListBytes, IntPtr.Zero, IntPtr.Zero))
                throw new Exception("UpdateProcThreadAttribute(HANDLE_LIST) failed err=" + Marshal.GetLastWin32Error());

            jobListPtr = Marshal.AllocHGlobal(IntPtr.Size);
            Marshal.WriteIntPtr(jobListPtr, hJob);
            if (!UpdateProcThreadAttribute(attrList, 0, (IntPtr)PROC_THREAD_ATTRIBUTE_JOB_LIST,
                jobListPtr, (IntPtr)IntPtr.Size, IntPtr.Zero, IntPtr.Zero))
                throw new Exception("UpdateProcThreadAttribute(JOB_LIST) failed err=" + Marshal.GetLastWin32Error());

            envBlock = BuildSanitizedEnvironmentBlock(sandboxDir, extraEnv);

            string sysRoot = Environment.GetEnvironmentVariable("SystemRoot") ?? @"C:\Windows";
            string appName;
            string cmdLine;
            if (!string.IsNullOrWhiteSpace(directExe))
            {
                appName = directExe;
                cmdLine = string.IsNullOrWhiteSpace(directArgs) ? ("\"" + directExe + "\"") : ("\"" + directExe + "\" " + directArgs);
            }
            else
            {
                appName = Path.Combine(sysRoot, "System32", "cmd.exe");
                string trimmed = command.Trim('\r', '\n');
                cmdLine = "\"" + appName + "\" /d /s /c \"" + trimmed + "\"";
            }

            var si = new STARTUPINFOEX();
            si.StartupInfo.cb = Marshal.SizeOf(typeof(STARTUPINFOEX));
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW;
            si.StartupInfo.wShowWindow = SW_HIDE;
            si.StartupInfo.hStdInput = hStdinRead;
            si.StartupInfo.hStdOutput = hStdoutWrite;
            si.StartupInfo.hStdError = hStderrWrite;
            si.lpAttributeList = attrList;

            PROCESS_INFORMATION pi;
            uint createFlags = EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT;
            if (!CreateProcessW(appName, cmdLine, IntPtr.Zero, IntPtr.Zero, true, createFlags, envBlock, canonWorkDir, ref si, out pi))
            {
                int err = Marshal.GetLastWin32Error();
                throw new Exception("CreateProcessW(AppContainer) failed err=" + err);
            }

            // Close child pipe ends and stdin write end immediately in parent so EOF works deterministically.
            CloseHandle(hStdinRead); hStdinRead = IntPtr.Zero;
            CloseHandle(hStdinWrite); hStdinWrite = IntPtr.Zero;
            CloseHandle(hStdoutWrite); hStdoutWrite = IntPtr.Zero;
            CloseHandle(hStderrWrite); hStderrWrite = IntPtr.Zero;

            // Release directory pins now that CreateProcessW has captured CWD.
            directoryPins.Dispose();

            bool resumed = false;
            var outDrain = new BoundedDrainResult();
            var errDrain = new BoundedDrainResult();
            Thread tOut = null;
            Thread tErr = null;
            try
            {
                // Fail-closed security verification BEFORE ResumeThread!
                VerifyChildTokenIsAppContainer(pi.hProcess, pSid);

                tOut = StartPipeDrain(hStdoutRead, maxOutputBytes, outDrain);
                stdoutOwnedByDrain = true;
                tErr = StartPipeDrain(hStderrRead, maxOutputBytes, errDrain);
                stderrOwnedByDrain = true;

                if (ResumeThread(pi.hThread) == uint.MaxValue)
                    throw new Exception("ResumeThread failed err=" + Marshal.GetLastWin32Error());
                resumed = true;

                uint waitRes = WaitForSingleObject(pi.hProcess, (uint)timeoutMs);
                if (waitRes != WAIT_OBJECT_0 && waitRes != WAIT_TIMEOUT)
                    throw new IOException("WaitForSingleObject failed err=" + Marshal.GetLastWin32Error());
                bool timedOut = (waitRes == WAIT_TIMEOUT);

                uint rawExitCode = 0;
                if (!timedOut)
                {
                    if (!GetExitCodeProcess(pi.hProcess, out rawExitCode))
                        throw new IOException("GetExitCodeProcess failed err=" + Marshal.GetLastWin32Error());
                }

                // Always terminate the entire job after main process exits or times out (guarantees 0 detached children).
                if (!TerminateJobObject(hJob, timedOut ? 1u : rawExitCode))
                    throw new IOException("TerminateJobObject failed err=" + Marshal.GetLastWin32Error());
                activeZeroEvent.Wait(2000);

                // Verify accounting shows 0 active processes (short bounded spin if kernel teardown still finishing).
                JOBOBJECT_BASIC_ACCOUNTING_INFORMATION acct;
                uint acctRet;
                if (!QueryInformationJobObject(hJob, JobObjectBasicAccountingInformation, out acct, (uint)Marshal.SizeOf(typeof(JOBOBJECT_BASIC_ACCOUNTING_INFORMATION)), out acctRet))
                    throw new IOException("Unable to query job accounting err=" + Marshal.GetLastWin32Error());
                var swZero = Stopwatch.StartNew();
                while (acct.ActiveProcesses > 0 && swZero.ElapsedMilliseconds < 1500)
                {
                    Thread.Sleep(25);
                    if (!QueryInformationJobObject(hJob, JobObjectBasicAccountingInformation, out acct, (uint)Marshal.SizeOf(typeof(JOBOBJECT_BASIC_ACCOUNTING_INFORMATION)), out acctRet))
                        throw new IOException("Unable to query job accounting err=" + Marshal.GetLastWin32Error());
                }

                if (acct.ActiveProcesses != 0)
                    throw new IOException("Sandbox job still has active processes after termination.");

                JOBOBJECT_EXTENDED_LIMIT_INFORMATION extOut;
                uint extRet;
                QueryInformationJobObject(hJob, JobObjectExtendedLimitInformation, out extOut, (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION)), out extRet);

                // Join pipe drains AFTER all job processes are dead so no grandchild holds write-ends open.
                tOut.Join(3000);
                tErr.Join(3000);

                // Stop IOCP thread cleanly before reading final flags.
                PostQueuedCompletionStatus(hIocp, 0, (UIntPtr)(ulong)IOCP_STOP_KEY.ToInt64(), IntPtr.Zero);
                iocpThread.Join(1000);
                iocpThread = null;

                // Give a final check if child exited due to runtime incompatibility (DLL init failure in AppContainer).
                uint compatCode = IsRuntimeIncompatibilityCode(rawExitCode) ? rawExitCode : observedAbnormalCode;
                bool runtimeIncompatible = !timedOut && !memoryLimitExceeded && !processLimitExceeded && compatCode != 0;
                string compatReason = runtimeIncompatible
                    ? ("Process failed DLL/runtime initialization inside AppContainer (status=0x" + compatCode.ToString("X8") +
                       "). .NET Framework 4.x CLR and incompatible Win32 runtimes cannot run inside AppContainer; refusing to downgrade to host execution.")
                    : "";

                int signedExit = timedOut ? -1 : unchecked((int)rawExitCode);
                double peakJobMb = Math.Round(extOut.PeakJobMemoryUsed.ToUInt64() / (1024.0 * 1024.0), 2);

                return new Dictionary<string, object>
                {
                    { "ok", true },
                    { "exitCode", signedExit },
                    { "exitCodeHex", "0x" + rawExitCode.ToString("X8") },
                    { "timedOut", timedOut },
                    { "memoryLimitExceeded", memoryLimitExceeded },
                    { "processLimitExceeded", processLimitExceeded },
                    { "runtimeIncompatible", runtimeIncompatible },
                    { "runtimeIncompatibleReason", compatReason },
                    { "abnormalExitCount", abnormalExitCount },
                    { "stdout", DecodeConsoleBytes(outDrain.Buffer.ToArray()) },
                    { "stderr", DecodeConsoleBytes(errDrain.Buffer.ToArray()) },
                    { "stdoutTruncated", outDrain.Truncated },
                    { "stderrTruncated", errDrain.Truncated },
                    { "elapsedMs", Math.Round(sw.Elapsed.TotalMilliseconds, 2) },
                    { "peakJobMemoryMb", peakJobMb },
                    { "totalProcesses", (int)acct.TotalProcesses },
                    { "activeProcessesAfterTerminate", (int)acct.ActiveProcesses },
                    { "verifiedAppContainer", true },
                    { "appContainerSid", sidStr },
                    { "profileName", profileName }
                };
            }
            catch
            {
                if (!resumed)
                    TerminateProcess(pi.hProcess, 1);
                TerminateJobObject(hJob, 1);
                throw;
            }
            finally
            {
                CloseHandle(pi.hThread);
                CloseHandle(pi.hProcess);
                outDrain.Buffer.Dispose();
                errDrain.Buffer.Dispose();
                activeZeroEvent.Dispose();
            }
        }
        finally
        {
            if (hIocp != IntPtr.Zero && iocpThread != null)
            {
                PostQueuedCompletionStatus(hIocp, 0, (UIntPtr)(ulong)IOCP_STOP_KEY.ToInt64(), IntPtr.Zero);
                iocpThread.Join(500);
            }
            if (hJob != IntPtr.Zero) CloseHandle(hJob);
            if (hIocp != IntPtr.Zero) CloseHandle(hIocp);
            directoryPins.Dispose();
            if (hStdinRead != IntPtr.Zero) CloseHandle(hStdinRead);
            if (hStdinWrite != IntPtr.Zero) CloseHandle(hStdinWrite);
            if (hStdoutWrite != IntPtr.Zero) CloseHandle(hStdoutWrite);
            if (hStderrWrite != IntPtr.Zero) CloseHandle(hStderrWrite);
            if (!stdoutOwnedByDrain && hStdoutRead != IntPtr.Zero) CloseHandle(hStdoutRead);
            if (!stderrOwnedByDrain && hStderrRead != IntPtr.Zero) CloseHandle(hStderrRead);
            if (attrList != IntPtr.Zero) { DeleteProcThreadAttributeList(attrList); Marshal.FreeHGlobal(attrList); }
            if (handleListPtr != IntPtr.Zero) Marshal.FreeHGlobal(handleListPtr);
            if (jobListPtr != IntPtr.Zero) Marshal.FreeHGlobal(jobListPtr);
            if (scPtr != IntPtr.Zero) Marshal.FreeHGlobal(scPtr);
            if (envBlock != IntPtr.Zero) Marshal.FreeHGlobal(envBlock);
            if (capArr != IntPtr.Zero) Marshal.FreeHGlobal(capArr);
            if (capSid != IntPtr.Zero) LocalFree(capSid);
            if (pSid != IntPtr.Zero) FreeSid(pSid);
        }
    }

    static Dictionary<string, object> DoCleanup(Dictionary<string, object> cfg)
    {
        var sw = Stopwatch.StartNew();
        string profileName = GetStr(cfg, "profileName", "");
        string sandboxDir = GetStr(cfg, "sandboxDir", "");
        bool removeLoopback = GetBool(cfg, "removeLoopbackExemption", false);

        int hrDel = 0;
        bool profileDeleted = false;
        string sidStr = "";
        if (!string.IsNullOrWhiteSpace(profileName))
        {
            ValidateProfileName(profileName);
            IntPtr pSid = IntPtr.Zero;
            if (DeriveAppContainerSidFromAppContainerName(profileName, out pSid) == 0 && pSid != IntPtr.Zero)
            {
                try { sidStr = SidToString(pSid); }
                finally { FreeSid(pSid); }
            }
            if (removeLoopback && !string.IsNullOrEmpty(sidStr))
            {
                try { ConfigureLoopbackExemption(sidStr, false); } catch { }
            }
            hrDel = DeleteAppContainerProfile(profileName);
            // S_OK (0) or ERROR_FILE_NOT_FOUND (0x80070002) both mean profile is gone.
            profileDeleted = (hrDel == 0 || hrDel == unchecked((int)0x80070002));
        }

        bool dirRemoved = true;
        string dirError = "";
        if (!string.IsNullOrWhiteSpace(sandboxDir))
        {
            string fullDir = Path.GetFullPath(sandboxDir);
            string root = (Path.GetPathRoot(fullDir) ?? "").TrimEnd('\\');
            if (string.Equals(root, fullDir.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase))
                throw new ArgumentException("Refusing to delete drive root: " + fullDir);
            for (int attempt = 0; attempt < 5; attempt++)
            {
                try
                {
                    SafeDeleteRecursive(fullDir);
                    dirRemoved = true;
                    break;
                }
                catch (Exception ex)
                {
                    dirError = ex.Message;
                    dirRemoved = false;
                }
                Thread.Sleep(100);
            }
        }

        return new Dictionary<string, object>
        {
            { "ok", profileDeleted && dirRemoved },
            { "profileName", profileName },
            { "appContainerSid", sidStr },
            { "deleteProfileHr", "0x" + hrDel.ToString("X8") },
            { "profileDeleted", profileDeleted },
            { "sandboxDirRemoved", dirRemoved },
            { "dirError", dirError },
            { "elapsedMs", Math.Round(sw.Elapsed.TotalMilliseconds, 2) }
        };
    }

    static bool IsLockFileHeld(string lockPath)
    {
        if (!File.Exists(lockPath)) return false;
        IntPtr h = CreateFileW(lockPath, GENERIC_READ, 0, IntPtr.Zero, OPEN_EXISTING, 0, IntPtr.Zero);
        if (h == INVALID_HANDLE_VALUE || h == IntPtr.Zero)
        {
            int err = Marshal.GetLastWin32Error();
            return err == 32; // ERROR_SHARING_VIOLATION -> live process holds exclusive lease
        }
        CloseHandle(h);
        return false;
    }

    static Dictionary<string, object> DoGc(Dictionary<string, object> cfg)
    {
        using (var lifecycleMutex = AcquireLifecycleMutex(15000))
        try
        {
            return DoGcLocked(cfg);
        }
        finally
        {
            try { lifecycleMutex.ReleaseMutex(); } catch { }
        }
    }

    static Dictionary<string, object> DoGcLocked(Dictionary<string, object> cfg)
    {
        var sw = Stopwatch.StartNew();
        string sandboxRoot = GetStr(cfg, "sandboxRoot", "");
        var activeProfiles = new HashSet<string>(GetStrList(cfg, "activeProfileNames"), StringComparer.OrdinalIgnoreCase);
        var activeDirs = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (string d in GetStrList(cfg, "activeSandboxDirs"))
            activeDirs.Add(Path.GetFullPath(d).TrimEnd('\\'));

        var deletedProfiles = new List<string>();
        var removedDirs = new List<string>();
        var skippedActive = new List<string>();
        var failed = new List<string>();

        // 1. Inspect metadata records in sandboxRoot first (authoritative cross-process lease check).
        var liveProfilesFromLocks = new HashSet<string>(activeProfiles, StringComparer.OrdinalIgnoreCase);
        var liveDirsFromLocks = new HashSet<string>(activeDirs, StringComparer.OrdinalIgnoreCase);
        var js = MakeJson();

        if (!string.IsNullOrWhiteSpace(sandboxRoot) && Directory.Exists(sandboxRoot))
        {
            foreach (string metaPath in Directory.GetFiles(sandboxRoot, ".agy_sandbox_*.meta.json"))
            {
                string lockPath = metaPath.Substring(0, metaPath.Length - ".meta.json".Length) + ".lock";
                Dictionary<string, object> meta = null;
                try { meta = js.Deserialize<Dictionary<string, object>>(File.ReadAllText(metaPath, Encoding.UTF8)); }
                catch { }

                string pName = GetStr(meta, "profileName", "");
                string sDir = GetStr(meta, "sandboxDir", "");
                bool hasLoopback = GetBool(meta, "allowLoopback", false);

                if (IsLockFileHeld(lockPath) || (!string.IsNullOrEmpty(pName) && activeProfiles.Contains(pName)))
                {
                    if (!string.IsNullOrEmpty(pName)) liveProfilesFromLocks.Add(pName);
                    if (!string.IsNullOrEmpty(sDir)) liveDirsFromLocks.Add(Path.GetFullPath(sDir).TrimEnd('\\'));
                    skippedActive.Add(string.IsNullOrEmpty(pName) ? metaPath : pName);
                    continue;
                }

                // Stale / crashed sandbox record -> clean profile + dir + meta/lock files.
                bool cleanOk = true;
                if (!string.IsNullOrEmpty(pName) && pName.StartsWith(ProfilePrefix, StringComparison.OrdinalIgnoreCase))
                {
                    if (hasLoopback)
                    {
                        IntPtr pSid = IntPtr.Zero;
                        if (DeriveAppContainerSidFromAppContainerName(pName, out pSid) == 0 && pSid != IntPtr.Zero)
                        {
                            try { ConfigureLoopbackExemption(SidToString(pSid), false); }
                            catch { }
                            finally { FreeSid(pSid); }
                        }
                    }
                    int hr = DeleteAppContainerProfile(pName);
                    if (hr == 0 || hr == unchecked((int)0x80070002))
                        deletedProfiles.Add(pName);
                    else
                    {
                        cleanOk = false;
                        failed.Add("profile:" + pName + ":0x" + hr.ToString("X8"));
                    }
                }
                if (!string.IsNullOrEmpty(sDir))
                {
                    try
                    {
                        sDir = Path.GetFullPath(sDir).TrimEnd('\\');
                        string root = Path.GetFullPath(sandboxRoot).TrimEnd('\\');
                        if (!string.Equals(Path.GetDirectoryName(sDir), root, StringComparison.Ordinal))
                            throw new UnauthorizedAccessException("Metadata directory is outside sandbox root.");
                        SafeDeleteRecursive(sDir);
                        removedDirs.Add(sDir);
                    }
                    catch (Exception ex)
                    {
                        cleanOk = false;
                        failed.Add("dir:" + sDir + ":" + ex.Message);
                    }
                }
                if (cleanOk)
                {
                    try { File.Delete(metaPath); } catch { }
                    try { if (File.Exists(lockPath)) File.Delete(lockPath); } catch { }
                }
            }

            // Sweep any remaining untrusted orphan directories directly inside sandboxRoot (not active/locked).
            foreach (string subDir in Directory.GetDirectories(sandboxRoot))
            {
                string norm = Path.GetFullPath(subDir).TrimEnd('\\');
                if (liveDirsFromLocks.Contains(norm)) continue;
                // Re-verify no newly-created held lock file references this directory before deletion.
                bool lockedNow = false;
                foreach (string mp in Directory.GetFiles(sandboxRoot, ".agy_sandbox_*.meta.json"))
                {
                    string lp = mp.Substring(0, mp.Length - ".meta.json".Length) + ".lock";
                    if (!IsLockFileHeld(lp)) continue;
                    try
                    {
                        var m2 = js.Deserialize<Dictionary<string, object>>(File.ReadAllText(mp, Encoding.UTF8));
                        string sd2 = GetStr(m2, "sandboxDir", "");
                        if (!string.IsNullOrEmpty(sd2) && string.Equals(Path.GetFullPath(sd2).TrimEnd('\\'), norm, StringComparison.OrdinalIgnoreCase))
                        {
                            lockedNow = true;
                            break;
                        }
                    }
                    catch { }
                }
                if (lockedNow) continue;
                try
                {
                    SafeDeleteRecursive(norm);
                    removedDirs.Add(norm);
                }
                catch (Exception ex)
                {
                    failed.Add("orphanDir:" + norm + ":" + ex.Message);
                }
            }
        }

        // 2. Sweep any remaining orphan Agy.Sandbox.* AppContainer profiles in HKCU Mappings.
        using (var hkcu64 = RegistryKey.OpenBaseKey(RegistryHive.CurrentUser, RegistryView.Registry64))
        using (var mappings = hkcu64.OpenSubKey(AppContainerMappingsKey, false))
        {
            if (mappings != null)
            {
                foreach (string sidKey in mappings.GetSubKeyNames())
                {
                    string moniker = null;
                    try
                    {
                        using (var sub = mappings.OpenSubKey(sidKey, false))
                        {
                            if (sub != null) moniker = sub.GetValue("Moniker") as string;
                        }
                    }
                    catch { }

                    if (string.IsNullOrEmpty(moniker) || !moniker.StartsWith(ProfilePrefix, StringComparison.OrdinalIgnoreCase))
                        continue;
                    if (liveProfilesFromLocks.Contains(moniker))
                    {
                        if (!skippedActive.Contains(moniker)) skippedActive.Add(moniker);
                        continue;
                    }
                    if (!string.IsNullOrWhiteSpace(sandboxRoot) &&
                        IsLockFileHeld(Path.Combine(sandboxRoot, ".agy_sandbox_" + moniker + ".lock")))
                    {
                        if (!skippedActive.Contains(moniker)) skippedActive.Add(moniker);
                        continue;
                    }
                    int hr = DeleteAppContainerProfile(moniker);
                    if (hr == 0 || hr == unchecked((int)0x80070002))
                    {
                        if (!deletedProfiles.Contains(moniker)) deletedProfiles.Add(moniker);
                    }
                    else
                    {
                        failed.Add("regProfile:" + moniker + ":0x" + hr.ToString("X8"));
                    }
                }
            }
        }

        return new Dictionary<string, object>
        {
            { "ok", failed.Count == 0 },
            { "deletedProfiles", deletedProfiles },
            { "removedDirs", removedDirs },
            { "skippedActive", skippedActive },
            { "failed", failed },
            { "elapsedMs", Math.Round(sw.Elapsed.TotalMilliseconds, 2) }
        };
    }

    static int Main(string[] args)
    {
        Console.InputEncoding = new UTF8Encoding(false);
        Console.OutputEncoding = new UTF8Encoding(false);
        // Suppress crash/WER error dialogs in runner and inherited AppContainer children.
        SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);

        var js = MakeJson();
        if (args.Length < 2 || args[1] != "--stdin")
        {
            Console.WriteLine(js.Serialize(new Dictionary<string, object>
            {
                { "ok", false },
                { "error", "Usage: AgySandboxRunner.exe <provision|exec|cleanup|gc> --stdin" }
            }));
            return 2;
        }

        string cmd = args[0].ToLowerInvariant();
        try
        {
            string raw = Console.In.ReadToEnd();
            if (string.IsNullOrWhiteSpace(raw))
                throw new ArgumentException("Empty JSON config on stdin.");
            var cfg = js.Deserialize<Dictionary<string, object>>(raw);
            if (cfg == null)
                throw new ArgumentException("Invalid JSON config object on stdin.");

            Dictionary<string, object> result;
            switch (cmd)
            {
                case "provision":
                    result = DoProvision(cfg);
                    break;
                case "exec":
                    result = DoExec(cfg);
                    break;
                case "cleanup":
                    result = DoCleanup(cfg);
                    break;
                case "gc":
                    result = DoGc(cfg);
                    break;
                default:
                    throw new ArgumentException("Unknown subcommand: " + cmd);
            }
            Console.WriteLine(js.Serialize(result));
            return (result.ContainsKey("ok") && Convert.ToBoolean(result["ok"])) ? 0 : 1;
        }
        catch (Exception ex)
        {
            Console.WriteLine(js.Serialize(new Dictionary<string, object>
            {
                { "ok", false },
                { "error", ex.GetType().Name + ": " + ex.Message }
            }));
            return 1;
        }
    }
}
