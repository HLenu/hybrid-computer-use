using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Automation;
using System.Windows.Forms;

// Lightweight click-through virtual cursor indicator shown inside the isolated Child Session
// so humans watching Live Preview can see AGY's live pointer & click pulses without stealing focus or clicks.
class AgyCursorOverlayForm : Form
{
    const int WS_EX_LAYERED = 0x00080000;
    const int WS_EX_TRANSPARENT = 0x00000020;
    const int WS_EX_TOOLWINDOW = 0x00000080;
    const int WS_EX_NOACTIVATE = 0x08000000;
    const int WS_EX_TOPMOST = 0x00000008;

    private bool _clicking = false;
    private readonly System.Windows.Forms.Timer _pulseTimer;

    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams
    {
        get
        {
            var cp = base.CreateParams;
            cp.ExStyle |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST;
            return cp;
        }
    }

    public AgyCursorOverlayForm()
    {
        Text = "AgyCursorOverlay";
        FormBorderStyle = FormBorderStyle.None;
        ShowInTaskbar = false;
        StartPosition = FormStartPosition.Manual;
        Size = new Size(92, 36);
        BackColor = Color.Magenta;
        TransparencyKey = Color.Magenta;
        TopMost = true;
        DoubleBuffered = true;

        _pulseTimer = new System.Windows.Forms.Timer { Interval = 350 };
        _pulseTimer.Tick += (s, e) =>
        {
            _pulseTimer.Stop();
            _clicking = false;
            Invalidate();
        };
    }

    public void UpdatePointer(int x, int y, bool clickPulse)
    {
        if (IsDisposed) return;
        BeginInvoke((Action)(() =>
        {
            Location = new Point(Math.Max(0, x - 16), Math.Max(0, y - 16));
            if (clickPulse)
            {
                _clicking = true;
                _pulseTimer.Stop();
                _pulseTimer.Start();
            }
            if (!Visible) Show();
            Invalidate();
        }));
    }

    public void HideOverlay()
    {
        if (IsDisposed) return;
        BeginInvoke((Action)(() => { if (Visible) Hide(); }));
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        var g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.Clear(Color.Magenta);

        Color ringColor = _clicking ? Color.FromArgb(255, 90, 95) : Color.FromArgb(0, 212, 255);
        using (var penOuter = new Pen(ringColor, _clicking ? 3.2f : 2.4f))
        using (var penInner = new Pen(Color.White, 1.4f))
        using (var dotBrush = new SolidBrush(ringColor))
        {
            if (_clicking)
            {
                g.DrawEllipse(penOuter, 3, 3, 26, 26);
                g.DrawEllipse(penInner, 8, 8, 16, 16);
            }
            else
            {
                g.DrawEllipse(penOuter, 6, 6, 20, 20);
                g.DrawEllipse(penInner, 9, 9, 14, 14);
            }
            g.FillEllipse(dotBrush, 13, 13, 6, 6);
        }

        var badgeRect = new Rectangle(34, 7, 50, 18);
        using (var bg = new SolidBrush(Color.FromArgb(24, 28, 36)))
        using (var border = new Pen(ringColor, 1.2f))
        using (var font = new Font("Segoe UI", 8f, FontStyle.Bold))
        using (var fg = new SolidBrush(Color.White))
        {
            g.FillRectangle(bg, badgeRect);
            g.DrawRectangle(border, badgeRect);
            g.DrawString(_clicking ? "CLICK" : "AGY", font, fg, 41, 9);
        }
    }
}

// In-Session Agent Daemon for ChildSessionBackend (v0.4.0).
// Upgrades:
//   - Input quiesce scope + takeover lease (pause waits for active input drain; abortable drag with guaranteed LEFTUP)
//   - UIA CacheRequest batch prefetch + generation-tagged refs (e1@<gen>)
//   - JPEG + quality + scale screenshots + parallel observe capture
//   - CreateProcessW(CREATE_SUSPENDED) + PROC_THREAD_ATTRIBUTE_HANDLE_LIST + JobObject + bounded stdout/stderr drain
//   - Zero-TOCTOU :0 port binding with agentReady callback to Host control port
//   - Constant-time token auth + bounded RPC line reader + GetLastInputInfo idle telemetry
class AgySessionAgent
{
    const uint INPUT_MOUSE = 0;
    const uint INPUT_KEYBOARD = 1;
    const uint MOUSEEVENTF_MOVE = 0x0001;
    const uint MOUSEEVENTF_LEFTDOWN = 0x0002;
    const uint MOUSEEVENTF_LEFTUP = 0x0004;
    const uint MOUSEEVENTF_RIGHTDOWN = 0x0008;
    const uint MOUSEEVENTF_RIGHTUP = 0x0010;
    const uint MOUSEEVENTF_MIDDLEDOWN = 0x0020;
    const uint MOUSEEVENTF_MIDDLEUP = 0x0040;
    const uint MOUSEEVENTF_WHEEL = 0x0800;
    const uint MOUSEEVENTF_HWHEEL = 0x01000;
    const uint MOUSEEVENTF_ABSOLUTE = 0x8000;
    const uint KEYEVENTF_KEYUP = 0x0002;
    const uint KEYEVENTF_UNICODE = 0x0004;

    const uint CREATE_SUSPENDED = 0x00000004;
    const uint CREATE_NO_WINDOW = 0x08000000;
    const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
    const int STARTF_USESTDHANDLES = 0x00000100;
    const int STARTF_USESHOWWINDOW = 0x00000001;
    const short SW_HIDE = 0;
    const uint HANDLE_FLAG_INHERIT = 0x00000001;
    const int PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002;
    const int JobObjectExtendedLimitInformation = 9;
    const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;
    const uint WAIT_OBJECT_0 = 0x00000000;
    const uint WAIT_TIMEOUT = 0x00000102;
    const uint WAIT_FAILED = 0xFFFFFFFF;
    const int DEFAULT_MAX_OUTPUT_BYTES = 2 * 1024 * 1024;
    const int MAX_RPC_LINE_CHARS = 4 * 1024 * 1024; // 4 MB request cap
    const int MAX_CONCURRENT_CONNS = 32;
    const int AUTH_FIRST_FRAME_MS = 5000;
    const int IDLE_KEEPALIVE_MS = 30000;
    const int MAX_FRAME_DEADLINE_MS = 15000;
    static readonly Dictionary<TcpClient, int> ActiveClients = new Dictionary<TcpClient, int>();

    [StructLayout(LayoutKind.Sequential)]
    struct INPUT { public uint type; public InputUnion U; }
    [StructLayout(LayoutKind.Explicit)]
    struct InputUnion
    {
        [FieldOffset(0)] public MOUSEINPUT mi;
        [FieldOffset(0)] public KEYBDINPUT ki;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct MOUSEINPUT { public int dx, dy; public uint mouseData, dwFlags, time; public IntPtr dwExtraInfo; }
    [StructLayout(LayoutKind.Sequential)]
    struct KEYBDINPUT { public ushort wVk, wScan; public uint dwFlags, time; public IntPtr dwExtraInfo; }
    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)]
    struct LASTINPUTINFO { public uint cbSize; public uint dwTime; }
    [StructLayout(LayoutKind.Sequential)]
    struct SECURITY_ATTRIBUTES { public int nLength; public IntPtr lpSecurityDescriptor; public bool bInheritHandle; }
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
    struct PROCESS_INFORMATION { public IntPtr hProcess, hThread; public uint dwProcessId, dwThreadId; }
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

    class BoundedDrainResult
    {
        public readonly MemoryStream Buffer = new MemoryStream();
        public volatile bool Truncated = false;
        public volatile string Error = null;
    }

    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int nIndex);
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hWnd);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);
    [DllImport("gdi32.dll")] static extern bool BitBlt(IntPtr hdcDest, int xd, int yd, int w, int h, IntPtr hdcSrc, int xs, int ys, int rop);
    [DllImport("user32.dll", SetLastError = true)] static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);
    [DllImport("user32.dll")] static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool BringWindowToTop(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("user32.dll")] static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr OpenInputDesktop(uint flags, bool inh, uint acc);
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr h);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern bool GetUserObjectInformation(IntPtr hObj, int nIndex, byte[] pvInfo, int nLength, out int lpnLengthNeeded);
    [DllImport("kernel32.dll")] static extern uint GetOEMCP();
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateJobObjectW(IntPtr lpJobAttributes, string lpName);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr hJob, int infoClass, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION info, uint len);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateJobObject(IntPtr hJob, uint uExitCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CreatePipe(out IntPtr hReadPipe, out IntPtr hWritePipe, ref SECURITY_ATTRIBUTES lpPipeAttributes, uint nSize);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetHandleInformation(IntPtr hObject, uint dwMask, uint dwFlags);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool InitializeProcThreadAttributeList(IntPtr lpAttributeList, int dwAttributeCount, int dwFlags, ref IntPtr lpSize);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool UpdateProcThreadAttribute(IntPtr lpAttributeList, uint dwFlags, IntPtr Attribute, IntPtr lpValue, IntPtr cbSize, IntPtr lpPreviousValue, IntPtr lpReturnSize);
    [DllImport("kernel32.dll")]
    static extern void DeleteProcThreadAttributeList(IntPtr lpAttributeList);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcessW(string lpApplicationName, StringBuilder lpCommandLine, IntPtr lpProcessAttributes, IntPtr lpThreadAttributes, bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment, string lpCurrentDirectory, ref STARTUPINFOEX lpStartupInfo, out PROCESS_INFORMATION lpProcessInformation);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint ResumeThread(IntPtr hThread);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool ReadFile(IntPtr hFile, byte[] lpBuffer, uint nNumberOfBytesToRead, out uint lpNumberOfBytesRead, IntPtr lpOverlapped);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr hObject);

    [ThreadStatic]
    static JavaScriptSerializer _tlsJson;
    static JavaScriptSerializer GetJson()
    {
        if (_tlsJson == null) _tlsJson = new JavaScriptSerializer { MaxJsonLength = 64 * 1024 * 1024 };
        return _tlsJson;
    }

    static readonly ImageCodecInfo JpegCodec = FindJpegCodec();
    static readonly CacheRequest UiaWalkCache = BuildUiaWalkCache();
    static readonly Dictionary<string, AutomationElement> RefMap = new Dictionary<string, AutomationElement>();
    static readonly object SyncLock = new object();
    static readonly object InputStateLock = new object();
    static readonly ManualResetEventSlim InputIdle = new ManualResetEventSlim(true);

    static readonly int _cachedPid;
    static readonly int _cachedSessionId;
    static readonly string _cachedUserName;
    static readonly bool _cachedIsAdmin;

    static AgySessionAgent()
    {
        using (var proc = Process.GetCurrentProcess())
        {
            _cachedPid = proc.Id;
            _cachedSessionId = proc.SessionId;
        }
        _cachedUserName = Environment.UserName;
        _cachedIsAdmin = IsCurrentUserAdmin();
    }

    static int _generation = 0;
    static long _uiGeneration = (Environment.TickCount & 0x3FF) + 1;
    static int _activeInputs = 0;
    static int _activeExecCount = 0;
    static TcpListener _activeListener = null;
    static volatile bool _manualPaused = false;
    static volatile string _takeoverLeaseId = "";
    static volatile bool _running = true;
    static volatile bool _cursorOverlayEnabled = true;
    static volatile bool _watchMode = false;
    static volatile string _token = "";
    static volatile string _workspaceDir = "";
    static AgyCursorOverlayForm _cursorForm = null;
    static readonly ManualResetEventSlim _cursorReady = new ManualResetEventSlim(false);

    static bool IsEffectivelyPaused()
    {
        return _manualPaused || !string.IsNullOrEmpty(_takeoverLeaseId);
    }

    static ImageCodecInfo FindJpegCodec()
    {
        try
        {
            foreach (var c in ImageCodecInfo.GetImageEncoders())
                if (c.FormatID == ImageFormat.Jpeg.Guid) return c;
        }
        catch { }
        return null;
    }

    static CacheRequest BuildUiaWalkCache()
    {
        var cr = new CacheRequest();
        cr.AutomationElementMode = AutomationElementMode.Full;
        cr.TreeScope = TreeScope.Element;
        cr.Add(AutomationElement.ControlTypeProperty);
        cr.Add(AutomationElement.NameProperty);
        cr.Add(AutomationElement.AutomationIdProperty);
        cr.Add(AutomationElement.ClassNameProperty);
        cr.Add(AutomationElement.IsEnabledProperty);
        cr.Add(AutomationElement.IsOffscreenProperty);
        cr.Add(AutomationElement.BoundingRectangleProperty);
        cr.Add(AutomationElement.IsInvokePatternAvailableProperty);
        cr.Add(AutomationElement.IsValuePatternAvailableProperty);
        cr.Add(AutomationElement.IsExpandCollapsePatternAvailableProperty);
        cr.Add(AutomationElement.IsTogglePatternAvailableProperty);
        cr.Add(AutomationElement.IsSelectionItemPatternAvailableProperty);
        cr.Add(AutomationElement.IsTextPatternAvailableProperty);
        cr.Add(ValuePattern.Pattern);
        cr.Add(ValuePattern.ValueProperty);
        return cr;
    }

    static bool FixedTimeEquals(string a, string b)
    {
        if (a == null || b == null) return false;
        int diff = a.Length ^ b.Length;
        int len = Math.Min(a.Length, b.Length);
        for (int i = 0; i < len; i++) diff |= a[i] ^ b[i];
        return diff == 0;
    }

    static string ReadBoundedLine(TcpClient client, StreamReader reader, int maxChars, int idleTimeoutMs, int frameDeadlineMs)
    {
        client.ReceiveTimeout = idleTimeoutMs;
        int ch = reader.Read();
        if (ch == -1) return null;
        if (ch == '\n') return "";

        var sw = Stopwatch.StartNew();
        var sb = new StringBuilder(256);
        int wireChars = 1;
        if (wireChars > maxChars) throw new InvalidOperationException("RPC request line exceeded max length.");
        if (ch != '\r') sb.Append((char)ch);

        try
        {
            while (true)
            {
                int remMs = frameDeadlineMs - (int)sw.ElapsedMilliseconds;
                if (remMs <= 0) throw new TimeoutException("RPC request frame exceeded deadline.");
                client.ReceiveTimeout = remMs;
                ch = reader.Read();
                if (ch == -1) break;
                if (ch == '\n') break;
                wireChars++;
                if (wireChars > maxChars) throw new InvalidOperationException("RPC request line exceeded max length.");
                if (ch != '\r') sb.Append((char)ch);
            }
        }
        finally
        {
            try { client.ReceiveTimeout = idleTimeoutMs; } catch { }
        }
        return sb.ToString();
    }

    static void BeginInputScope()
    {
        lock (InputStateLock)
        {
            if (IsEffectivelyPaused())
                throw new InvalidOperationException("Computer is paused. Call resume() before sending actions.");
            _activeInputs++;
            InputIdle.Reset();
        }
    }

    static void EndInputScope()
    {
        lock (InputStateLock)
        {
            _activeInputs = Math.Max(0, _activeInputs - 1);
            if (_activeInputs == 0) InputIdle.Set();
        }
    }

    static long GetLastInputIdleMs()
    {
        try
        {
            var lii = new LASTINPUTINFO { cbSize = (uint)Marshal.SizeOf(typeof(LASTINPUTINFO)) };
            if (!GetLastInputInfo(ref lii)) return -1;
            uint now = unchecked((uint)Environment.TickCount);
            uint elapsed = unchecked(now - lii.dwTime);
            // Guard against anomalous wraparound (> 24 days)
            if (elapsed > 2073600000u) return -1;
            return (long)elapsed;
        }
        catch { return -1; }
    }

    static bool IsCurrentUserAdmin()
    {
        try
        {
            using (var id = WindowsIdentity.GetCurrent())
            {
                var p = new WindowsPrincipal(id);
                return p.IsInRole(WindowsBuiltInRole.Administrator);
            }
        }
        catch { return false; }
    }

    static void StartCursorOverlayThread()
    {
        var t = new Thread(() =>
        {
            Application.EnableVisualStyles();
            var form = new AgyCursorOverlayForm();
            var handle = form.Handle;
            _cursorForm = form;
            _cursorReady.Set();
            Application.Run();
        });
        t.SetApartmentState(ApartmentState.STA);
        t.IsBackground = true;
        t.Start();
        _cursorReady.Wait(3000);
    }

    static void NotifyCursor(int x, int y, bool clickPulse)
    {
        if (!_cursorOverlayEnabled || _cursorForm == null || IsEffectivelyPaused()) return;
        try { _cursorForm.UpdatePointer(x, y, clickPulse); } catch { }
    }

    static void HideCursor()
    {
        if (_cursorForm == null) return;
        try { _cursorForm.HideOverlay(); } catch { }
    }

    static string GetInputDesktopName()
    {
        IntPtr h = OpenInputDesktop(0, false, 0x0001);
        if (h == IntPtr.Zero) return "";
        try
        {
            byte[] buf = new byte[256]; int need;
            if (GetUserObjectInformation(h, 2, buf, buf.Length, out need))
                return Encoding.Unicode.GetString(buf, 0, Math.Max(0, need - 2));
            return "";
        }
        finally { CloseDesktop(h); }
    }

    static void EnsureDesktopReady()
    {
        string d = GetInputDesktopName();
        if (!string.Equals(d, "Default", StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("Session input desktop is not Default (current='" + d + "').");
    }

    static int GetInt(Dictionary<string, object> p, string k, int def)
    {
        if (p == null || !p.ContainsKey(k) || p[k] == null) return def;
        return Convert.ToInt32(p[k]);
    }
    static double GetDouble(Dictionary<string, object> p, string k, double def)
    {
        if (p == null || !p.ContainsKey(k) || p[k] == null) return def;
        return Convert.ToDouble(p[k]);
    }
    static bool GetBool(Dictionary<string, object> p, string k, bool def)
    {
        if (p == null || !p.ContainsKey(k) || p[k] == null) return def;
        return Convert.ToBoolean(p[k]);
    }
    static string GetStr(Dictionary<string, object> p, string k, string def)
    {
        if (p == null || !p.ContainsKey(k) || p[k] == null) return def;
        return Convert.ToString(p[k]);
    }

    static Dictionary<string, object> DoPing()
    {
        return new Dictionary<string, object>
        {
            { "sessionId", _cachedSessionId },
            { "pid", _cachedPid },
            { "user", _cachedUserName },
            { "isAdmin", _cachedIsAdmin },
            { "bootMode", _watchMode ? "auto_watch" : "direct" },
            { "workspaceDir", _workspaceDir },
            { "screenWidth", GetSystemMetrics(0) },
            { "screenHeight", GetSystemMetrics(1) },
            { "inputDesktop", GetInputDesktopName() },
            { "paused", IsEffectivelyPaused() },
            { "manualPaused", _manualPaused },
            { "takeoverActive", !string.IsNullOrEmpty(_takeoverLeaseId) },
            { "activeInputs", Thread.VolatileRead(ref _activeInputs) },
            { "activeExecCount", Thread.VolatileRead(ref _activeExecCount) },
            { "lastInputIdleMs", GetLastInputIdleMs() },
            { "uiGeneration", Interlocked.Read(ref _uiGeneration) },
            { "cursorOverlay", _cursorOverlayEnabled }
        };
    }

    static Dictionary<string, object> DoPause(Dictionary<string, object> p)
    {
        int waitForIdleMs = Math.Max(0, Math.Min(10000, GetInt(p, "waitForIdleMs", 3000)));
        string takeoverLease = GetStr(p, "takeoverLease", "");

        lock (InputStateLock)
        {
            if (!string.IsNullOrEmpty(takeoverLease))
                _takeoverLeaseId = takeoverLease;
            else
                _manualPaused = true;
        }
        HideCursor();

        bool quiesced = waitForIdleMs == 0 ? InputIdle.IsSet : InputIdle.Wait(waitForIdleMs);
        return new Dictionary<string, object>
        {
            { "paused", IsEffectivelyPaused() },
            { "manualPaused", _manualPaused },
            { "takeoverActive", !string.IsNullOrEmpty(_takeoverLeaseId) },
            { "inputQuiesced", quiesced },
            { "activeInputs", Thread.VolatileRead(ref _activeInputs) }
        };
    }

    static Dictionary<string, object> DoResume(Dictionary<string, object> p)
    {
        string releaseLease = GetStr(p, "releaseTakeoverLease", "");
        lock (InputStateLock)
        {
            if (!string.IsNullOrEmpty(releaseLease))
            {
                if (!string.IsNullOrEmpty(_takeoverLeaseId) && FixedTimeEquals(_takeoverLeaseId, releaseLease))
                    _takeoverLeaseId = "";
            }
            else
            {
                if (!string.IsNullOrEmpty(_takeoverLeaseId))
                    throw new InvalidOperationException("Human Take Control is active; cannot resume until human returns control.");
                _manualPaused = false;
            }
        }
        return new Dictionary<string, object>
        {
            { "paused", IsEffectivelyPaused() },
            { "manualPaused", _manualPaused },
            { "takeoverActive", !string.IsNullOrEmpty(_takeoverLeaseId) }
        };
    }

    static List<Dictionary<string, object>> DoListWindows()
    {
        IntPtr fg = GetForegroundWindow();
        var result = new List<Dictionary<string, object>>();
        EnumWindows((h, l) =>
        {
            if (!IsWindowVisible(h)) return true;
            RECT r;
            if (!GetWindowRect(h, out r)) return true;
            int w = r.Right - r.Left, hgt = r.Bottom - r.Top;
            if (w < 10 || hgt < 10) return true;

            var sbT = new StringBuilder(256);
            var sbC = new StringBuilder(128);
            GetWindowText(h, sbT, 256);
            GetClassName(h, sbC, 128);
            string title = sbT.ToString();
            string cls = sbC.ToString();
            if (title == "AgyCursorOverlay") return true;
            if (string.IsNullOrEmpty(title) && cls != "Notepad" && !cls.StartsWith("Chrome_WidgetWin")) return true;

            uint pid;
            GetWindowThreadProcessId(h, out pid);
            string pname = "";
            try { pname = Process.GetProcessById((int)pid).ProcessName; } catch { }

            result.Add(new Dictionary<string, object>
            {
                { "hwnd", "0x" + h.ToString("X") },
                { "pid", (int)pid },
                { "processName", pname },
                { "className", cls },
                { "title", title },
                { "isForeground", h == fg },
                { "isMinimized", IsIconic(h) },
                { "rect", new Dictionary<string, int> { { "x", r.Left }, { "y", r.Top }, { "width", w }, { "height", hgt } } }
            });
            return true;
        }, IntPtr.Zero);
        return result;
    }

    static void DrawSetOfMark(Bitmap bmp, List<Dictionary<string, object>> elements)
    {
        if (elements == null || elements.Count == 0) return;
        int sw = bmp.Width, sh = bmp.Height;
        var palette = new[]
        {
            Color.FromArgb(230, 0, 168, 255),
            Color.FromArgb(230, 255, 82, 82),
            Color.FromArgb(230, 46, 204, 113),
            Color.FromArgb(230, 243, 156, 18),
            Color.FromArgb(230, 155, 89, 182)
        };

        using (var g = Graphics.FromImage(bmp))
        using (var font = new Font("Segoe UI", 8.5f, FontStyle.Bold))
        using (var textBrush = new SolidBrush(Color.White))
        {
            g.SmoothingMode = SmoothingMode.AntiAlias;
            int idx = 0;
            foreach (var item in elements)
            {
                int depth = Convert.ToInt32(item["depth"]);
                if (depth == 0) continue;
                var rectDict = item["rect"] as Dictionary<string, int>;
                if (rectDict == null) continue;
                int x = rectDict["x"], y = rectDict["y"], w = rectDict["width"], h = rectDict["height"];
                if (w < 6 || h < 6) continue;
                if (w > sw * 0.92 && h > sh * 0.92) continue;

                string role = Convert.ToString(item["role"]);
                var pats = item["patterns"] as List<string>;
                bool actionable = (pats != null && pats.Count > 0)
                    || role == "Button" || role == "MenuItem" || role == "Edit" || role == "Document"
                    || role == "CheckBox" || role == "RadioButton" || role == "ComboBox"
                    || role == "TabItem" || role == "Hyperlink" || role == "ListItem";
                if (!actionable) continue;

                string refId = Convert.ToString(item["ref"]);
                Color col = palette[idx % palette.Length];
                idx++;

                using (var pen = new Pen(col, 1.8f))
                using (var tagBg = new SolidBrush(col))
                {
                    g.DrawRectangle(pen, x, y, w, h);
                    SizeF sz = g.MeasureString(refId, font);
                    int tx = Math.Max(0, Math.Min(sw - (int)sz.Width - 6, x));
                    int ty = y >= 18 ? (y - 16) : y;
                    g.FillRectangle(tagBg, tx, ty, sz.Width + 5, 16);
                    g.DrawString(refId, font, textBrush, tx + 2, ty + 1);
                }
            }
        }
    }

    static byte[] EncodeBitmap(Bitmap bmp, string format, int quality)
    {
        using (var ms = new MemoryStream())
        {
            if (format == "jpeg" && JpegCodec != null)
            {
                using (var eps = new EncoderParameters(1))
                using (var ep = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, (long)quality))
                {
                    eps.Param[0] = ep;
                    bmp.Save(ms, JpegCodec, eps);
                }
            }
            else
            {
                bmp.Save(ms, ImageFormat.Png);
            }
            return ms.ToArray();
        }
    }

    static Dictionary<string, object> DoScreenshot(Dictionary<string, object> p, List<Dictionary<string, object>> somElements = null)
    {
        EnsureDesktopReady();
        string savePath = GetStr(p, "savePath", "");
        bool includeBase64 = GetBool(p, "includeBase64", true);
        string reqFmt = GetStr(p, "imageFormat", "png").Trim().ToLowerInvariant();
        string format = (reqFmt == "jpeg" || reqFmt == "jpg") ? "jpeg" : "png";
        int quality = Math.Max(10, Math.Min(100, GetInt(p, "imageQuality", 75)));
        double scale = Math.Max(0.25, Math.Min(1.0, GetDouble(p, "imageScale", 1.0)));

        int w = Math.Max(1, GetSystemMetrics(0));
        int h = Math.Max(1, GetSystemMetrics(1));

        using (var bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb))
        {
            using (var g = Graphics.FromImage(bmp))
            {
                IntPtr hdcSrc = IntPtr.Zero;
                IntPtr hdcDst = IntPtr.Zero;
                bool ok;
                try
                {
                    hdcSrc = GetDC(IntPtr.Zero);
                    if (hdcSrc == IntPtr.Zero) throw new Exception("GetDC(0) failed in session.");
                    hdcDst = g.GetHdc();
                    ok = BitBlt(hdcDst, 0, 0, w, h, hdcSrc, 0, 0, 0x00CC0020);
                }
                finally
                {
                    if (hdcDst != IntPtr.Zero) g.ReleaseHdc(hdcDst);
                    if (hdcSrc != IntPtr.Zero) ReleaseDC(IntPtr.Zero, hdcSrc);
                }
                if (!ok) throw new Exception("BitBlt failed in session.");
            }
            if (somElements != null && somElements.Count > 0)
                DrawSetOfMark(bmp, somElements);

            Bitmap outBmp = bmp;
            Bitmap scaledBmp = null;
            int outW = w, outH = h;
            try
            {
                if (scale < 0.999)
                {
                    outW = Math.Max(1, (int)Math.Round(w * scale));
                    outH = Math.Max(1, (int)Math.Round(h * scale));
                    scaledBmp = new Bitmap(outW, outH, PixelFormat.Format32bppArgb);
                    using (var sg = Graphics.FromImage(scaledBmp))
                    {
                        sg.InterpolationMode = InterpolationMode.HighQualityBicubic;
                        sg.DrawImage(bmp, 0, 0, outW, outH);
                    }
                    outBmp = scaledBmp;
                }

                bool needSave = !string.IsNullOrEmpty(savePath);
                string b64 = null;
                if (needSave || includeBase64)
                {
                    string saveFmt = format;
                    if (needSave)
                    {
                        string ext = Path.GetExtension(savePath).ToLowerInvariant();
                        if (ext == ".png") saveFmt = "png";
                        else if (ext == ".jpg" || ext == ".jpeg") saveFmt = "jpeg";
                    }

                    byte[] b64Bytes = includeBase64 ? EncodeBitmap(outBmp, format, quality) : null;
                    if (needSave)
                    {
                        byte[] diskBytes = (b64Bytes != null && saveFmt == format) ? b64Bytes : EncodeBitmap(outBmp, saveFmt, quality);
                        string dir = Path.GetDirectoryName(savePath);
                        if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
                        File.WriteAllBytes(savePath, diskBytes);
                    }
                    if (b64Bytes != null)
                    {
                        b64 = Convert.ToBase64String(b64Bytes);
                    }
                }
                return new Dictionary<string, object>
                {
                    { "width", outW },
                    { "height", outH },
                    { "nativeWidth", w },
                    { "nativeHeight", h },
                    { "scale", Math.Round(scale, 3) },
                    { "format", format },
                    { "mimeType", format == "jpeg" ? "image/jpeg" : "image/png" },
                    { "annotated", somElements != null && somElements.Count > 0 },
                    { "path", savePath },
                    { "base64", b64 }
                };
            }
            finally
            {
                if (scaledBmp != null) scaledBmp.Dispose();
            }
        }
    }

    static void WalkUiaCached(
        AutomationElement el,
        int depth,
        int maxDepth,
        int maxElements,
        long uiGen,
        List<Dictionary<string, object>> items)
    {
        if (el == null || depth > maxDepth || items.Count >= maxElements) return;

        string role = "", name = "", autoId = "", cls = "", val = "";
        bool enabled = false;
        System.Windows.Rect rect = System.Windows.Rect.Empty;
        var patterns = new List<string>(6);
        try
        {
            var cached = el.Cached;
            role = cached.ControlType != null ? cached.ControlType.ProgrammaticName.Replace("ControlType.", "") : "";
            name = cached.Name ?? "";
            autoId = cached.AutomationId ?? "";
            cls = cached.ClassName ?? "";
            enabled = cached.IsEnabled;
            rect = cached.BoundingRectangle;
            if (name == "AgyCursorOverlay") return;
            if (cached.IsOffscreen && role != "MenuItem" && role != "Menu") return;

            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsInvokePatternAvailableProperty))) patterns.Add("invoke");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsValuePatternAvailableProperty))) patterns.Add("setValue");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsExpandCollapsePatternAvailableProperty))) patterns.Add("expand");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsTogglePatternAvailableProperty))) patterns.Add("toggle");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsSelectionItemPatternAvailableProperty))) patterns.Add("select");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsTextPatternAvailableProperty))) patterns.Add("text");

            object patObj;
            if (patterns.Contains("setValue") && el.TryGetCachedPattern(ValuePattern.Pattern, out patObj))
            {
                val = ((ValuePattern)patObj).Cached.Value ?? "";
                if (val.Length > 200) val = val.Substring(0, 200) + "...";
            }
            else if (patterns.Contains("text") && (role == "Document" || role == "Edit") && el.TryGetCurrentPattern(TextPattern.Pattern, out patObj))
            {
                val = ((TextPattern)patObj).DocumentRange.GetText(200) ?? "";
            }
        }
        catch { return; }

        bool interesting = depth == 0 || !string.IsNullOrEmpty(name) || !string.IsNullOrEmpty(autoId)
            || patterns.Count > 0 || role == "Edit" || role == "Document" || role == "Button" || role == "MenuItem";

        if (interesting && !rect.IsEmpty && rect.Width > 0 && rect.Height > 0)
        {
            string refId = "e" + (items.Count + 1) + "@" + uiGen;
            RefMap[refId] = el;
            items.Add(new Dictionary<string, object>
            {
                { "ref", refId },
                { "depth", depth },
                { "role", role },
                { "name", name },
                { "automationId", autoId },
                { "className", cls },
                { "value", val },
                { "enabled", enabled },
                { "patterns", patterns },
                { "rect", new Dictionary<string, int> {
                    { "x", (int)Math.Round(rect.X) },
                    { "y", (int)Math.Round(rect.Y) },
                    { "width", (int)Math.Round(rect.Width) },
                    { "height", (int)Math.Round(rect.Height) }
                }}
            });
        }

        if (depth >= maxDepth || items.Count >= maxElements) return;
        try
        {
            var walker = TreeWalker.ControlViewWalker;
            var child = walker.GetFirstChild(el, UiaWalkCache);
            while (child != null && items.Count < maxElements)
            {
                WalkUiaCached(child, depth + 1, maxDepth, maxElements, uiGen, items);
                child = walker.GetNextSibling(child, UiaWalkCache);
            }
        }
        catch { }
    }

    static Dictionary<string, object> DoInspectUI(Dictionary<string, object> p)
    {
        string hwndHex = GetStr(p, "hwnd", "");
        int maxDepth = GetInt(p, "maxDepth", 5);
        int maxElements = GetInt(p, "maxElements", 120);

        IntPtr target = IntPtr.Zero;
        if (!string.IsNullOrEmpty(hwndHex))
        {
            string clean = hwndHex.StartsWith("0x", StringComparison.OrdinalIgnoreCase) ? hwndHex.Substring(2) : hwndHex;
            target = (IntPtr)Convert.ToInt64(clean, 16);
        }
        else
        {
            target = GetForegroundWindow();
        }

        long uiGen = Interlocked.Increment(ref _uiGeneration);
        RefMap.Clear();
        var items = new List<Dictionary<string, object>>();
        string title = "";
        if (target != IntPtr.Zero)
        {
            var sb = new StringBuilder(256);
            GetWindowText(target, sb, 256);
            title = sb.ToString();
            AutomationElement root = null;
            try
            {
                var rawRoot = AutomationElement.FromHandle(target);
                if (rawRoot != null) root = rawRoot.GetUpdatedCache(UiaWalkCache);
            }
            catch { root = null; }
            if (root != null)
                WalkUiaCached(root, 0, maxDepth, maxElements, uiGen, items);
        }
        else
        {
            try
            {
                var rootCached = AutomationElement.RootElement.GetUpdatedCache(UiaWalkCache);
                WalkUiaCached(rootCached, 0, Math.Min(2, maxDepth), maxElements, uiGen, items);
            }
            catch { }
        }

        return new Dictionary<string, object>
        {
            { "hwnd", "0x" + target.ToString("X") },
            { "title", title },
            { "uiGeneration", uiGen },
            { "elements", items }
        };
    }

    static Dictionary<string, object> DoObserve(Dictionary<string, object> p)
    {
        bool includeScreenshot = GetBool(p, "includeScreenshot", true);
        bool annotate = GetBool(p, "annotate", false);

        Task<Dictionary<string, object>> parallelShot = null;
        if (includeScreenshot && !annotate)
        {
            parallelShot = Task.Factory.StartNew(() => DoScreenshot(p, null));
        }

        var ui = DoInspectUI(p);
        var windows = DoListWindows();
        var res = new Dictionary<string, object>
        {
            { "screen", new Dictionary<string, int> { { "width", GetSystemMetrics(0) }, { "height", GetSystemMetrics(1) } } },
            { "paused", IsEffectivelyPaused() },
            { "uiGeneration", ui["uiGeneration"] },
            { "windows", windows },
            { "ui", ui }
        };
        if (includeScreenshot)
        {
            if (parallelShot != null)
            {
                res["screenshot"] = parallelShot.GetAwaiter().GetResult();
            }
            else
            {
                var elements = annotate ? (ui["elements"] as List<Dictionary<string, object>>) : null;
                res["screenshot"] = DoScreenshot(p, elements);
            }
        }
        return res;
    }

    static void MoveAbs(int x, int y, bool clickPulse = false)
    {
        int sw = Math.Max(2, GetSystemMetrics(0));
        int sh = Math.Max(2, GetSystemMetrics(1));
        NotifyCursor(x, y, clickPulse);
        SetCursorPos(x, y);
        var inp = new INPUT[1];
        inp[0].type = INPUT_MOUSE;
        inp[0].U.mi.dx = (int)Math.Round(x * 65535.0 / (sw - 1));
        inp[0].U.mi.dy = (int)Math.Round(y * 65535.0 / (sh - 1));
        inp[0].U.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE;
        SendInput(1, inp, Marshal.SizeOf(typeof(INPUT)));
    }

    static void SendMouseFlags(uint flags, uint mouseData = 0)
    {
        var inp = new INPUT[1];
        inp[0].type = INPUT_MOUSE;
        inp[0].U.mi.dwFlags = flags;
        inp[0].U.mi.mouseData = mouseData;
        uint sent = SendInput(1, inp, Marshal.SizeOf(typeof(INPUT)));
        if (sent == 0) throw new Exception("SendInput(mouse) failed err=" + Marshal.GetLastWin32Error());
    }

    static Dictionary<string, object> DoClick(Dictionary<string, object> p, bool dbl)
    {
        EnsureDesktopReady();
        BeginInputScope();
        try
        {
            int x = GetInt(p, "x", 0), y = GetInt(p, "y", 0);
            int settleMs = Math.Max(0, Math.Min(200, GetInt(p, "settleMs", 15)));
            int holdMs = Math.Max(0, Math.Min(200, GetInt(p, "holdMs", 15)));
            string btn = GetStr(p, "button", "left").ToLowerInvariant();
            uint down = MOUSEEVENTF_LEFTDOWN, up = MOUSEEVENTF_LEFTUP;
            if (btn == "right") { down = MOUSEEVENTF_RIGHTDOWN; up = MOUSEEVENTF_RIGHTUP; }
            else if (btn == "middle") { down = MOUSEEVENTF_MIDDLEDOWN; up = MOUSEEVENTF_MIDDLEUP; }

            MoveAbs(x, y, true);
            if (settleMs > 0) Thread.Sleep(settleMs);
            int times = dbl ? 2 : 1;
            for (int i = 0; i < times; i++)
            {
                if (IsEffectivelyPaused())
                    throw new InvalidOperationException("Click interrupted by pause.");
                bool isDown = false;
                try
                {
                    SendMouseFlags(down);
                    isDown = true;
                    if (holdMs > 0) Thread.Sleep(holdMs);
                }
                finally
                {
                    if (isDown) { try { SendMouseFlags(up); } catch { } }
                }
                if (dbl && i == 0) Thread.Sleep(50);
            }
            return new Dictionary<string, object> { { "ok", true }, { "x", x }, { "y", y }, { "double", dbl }, { "button", btn } };
        }
        finally
        {
            EndInputScope();
        }
    }

    static Dictionary<string, object> DoMove(Dictionary<string, object> p)
    {
        EnsureDesktopReady();
        BeginInputScope();
        try
        {
            int x = GetInt(p, "x", 0), y = GetInt(p, "y", 0);
            MoveAbs(x, y, false);
            return new Dictionary<string, object> { { "ok", true }, { "x", x }, { "y", y } };
        }
        finally
        {
            EndInputScope();
        }
    }

    static Dictionary<string, object> DoDrag(Dictionary<string, object> p)
    {
        EnsureDesktopReady();
        BeginInputScope();
        try
        {
            int x1 = GetInt(p, "x1", 0), y1 = GetInt(p, "y1", 0);
            int x2 = GetInt(p, "x2", 0), y2 = GetInt(p, "y2", 0);
            int steps = Math.Max(2, GetInt(p, "steps", 12));
            int settleMs = Math.Max(0, Math.Min(200, GetInt(p, "settleMs", 25)));
            int stepDelayMs = Math.Max(0, Math.Min(100, GetInt(p, "stepDelayMs", 12)));

            MoveAbs(x1, y1, true);
            if (settleMs > 0) Thread.Sleep(settleMs);
            if (IsEffectivelyPaused())
                throw new InvalidOperationException("Drag interrupted by pause before mouse down.");

            bool buttonDown = false;
            bool interrupted = false;
            try
            {
                SendMouseFlags(MOUSEEVENTF_LEFTDOWN);
                buttonDown = true;
                for (int i = 1; i <= steps; i++)
                {
                    if (IsEffectivelyPaused())
                    {
                        interrupted = true;
                        break;
                    }
                    int cx = x1 + (x2 - x1) * i / steps;
                    int cy = y1 + (y2 - y1) * i / steps;
                    MoveAbs(cx, cy, true);
                    if (stepDelayMs > 0) Thread.Sleep(stepDelayMs);
                }
            }
            finally
            {
                if (buttonDown) { try { SendMouseFlags(MOUSEEVENTF_LEFTUP); } catch { } }
            }
            if (interrupted)
                throw new InvalidOperationException("Drag interrupted by pause (mouse button released cleanly).");
            return new Dictionary<string, object> { { "ok", true } };
        }
        finally
        {
            EndInputScope();
        }
    }

    static Dictionary<string, object> DoScroll(Dictionary<string, object> p)
    {
        EnsureDesktopReady();
        BeginInputScope();
        try
        {
            int settleMs = Math.Max(0, Math.Min(200, GetInt(p, "settleMs", 12)));
            if (p.ContainsKey("x") && p.ContainsKey("y"))
            {
                MoveAbs(GetInt(p, "x", 0), GetInt(p, "y", 0), false);
                if (settleMs > 0) Thread.Sleep(settleMs);
            }
            if (IsEffectivelyPaused())
                throw new InvalidOperationException("Scroll interrupted by pause.");
            int dy = GetInt(p, "deltaY", 0);
            int dx = GetInt(p, "deltaX", 0);
            if (dy != 0) SendMouseFlags(MOUSEEVENTF_WHEEL, unchecked((uint)dy));
            if (dx != 0) SendMouseFlags(MOUSEEVENTF_HWHEEL, unchecked((uint)dx));
            return new Dictionary<string, object> { { "ok", true }, { "deltaY", dy }, { "deltaX", dx } };
        }
        finally
        {
            EndInputScope();
        }
    }

    static void TypeUnicodeRaw(string text)
    {
        var list = new List<INPUT>();
        foreach (char c in text)
        {
            if (c == '\r') continue;
            if (c == '\n')
            {
                var d = new INPUT { type = INPUT_KEYBOARD }; d.U.ki.wVk = 0x0D;
                var u = new INPUT { type = INPUT_KEYBOARD }; u.U.ki.wVk = 0x0D; u.U.ki.dwFlags = KEYEVENTF_KEYUP;
                list.Add(d); list.Add(u);
                continue;
            }
            var kd = new INPUT { type = INPUT_KEYBOARD }; kd.U.ki.wScan = c; kd.U.ki.dwFlags = KEYEVENTF_UNICODE;
            var ku = new INPUT { type = INPUT_KEYBOARD }; ku.U.ki.wScan = c; ku.U.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP;
            list.Add(kd); list.Add(ku);
        }
        if (list.Count == 0) return;
        uint sent = SendInput((uint)list.Count, list.ToArray(), Marshal.SizeOf(typeof(INPUT)));
        if (sent != (uint)list.Count)
            throw new Exception("SendInput(type) incomplete (" + sent + "/" + list.Count + ") err=" + Marshal.GetLastWin32Error());
    }

    static Dictionary<string, object> DoType(Dictionary<string, object> p)
    {
        EnsureDesktopReady();
        BeginInputScope();
        try
        {
            string text = GetStr(p, "text", "");
            TypeUnicodeRaw(text);
            return new Dictionary<string, object> { { "ok", true }, { "length", text.Length } };
        }
        finally
        {
            EndInputScope();
        }
    }

    static ushort ResolveVk(string name)
    {
        string k = name.Trim().ToLowerInvariant();
        switch (k)
        {
            case "ctrl": case "control": return 0x11;
            case "alt": case "menu": return 0x12;
            case "shift": return 0x10;
            case "win": case "meta": case "lwin": return 0x5B;
            case "enter": case "return": return 0x0D;
            case "tab": return 0x09;
            case "esc": case "escape": return 0x1B;
            case "space": return 0x20;
            case "backspace": case "bs": return 0x08;
            case "delete": case "del": return 0x2E;
            case "home": return 0x24;
            case "end": return 0x23;
            case "pageup": case "pgup": return 0x21;
            case "pagedown": case "pgdn": return 0x22;
            case "left": return 0x25;
            case "up": return 0x26;
            case "right": return 0x27;
            case "down": return 0x28;
        }
        if (k.StartsWith("f") && k.Length <= 3)
        {
            int fn;
            if (int.TryParse(k.Substring(1), out fn) && fn >= 1 && fn <= 12) return (ushort)(0x6F + fn);
        }
        if (k.Length == 1)
        {
            char c = char.ToUpperInvariant(k[0]);
            if ((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')) return (ushort)c;
        }
        throw new ArgumentException("Unknown key name: " + name);
    }

    static void SendKeyCombo(string combo)
    {
        var parts = combo.Split('+');
        var vks = new List<ushort>();
        foreach (var part in parts) vks.Add(ResolveVk(part));
        var list = new List<INPUT>();
        foreach (var vk in vks)
        {
            var d = new INPUT { type = INPUT_KEYBOARD }; d.U.ki.wVk = vk;
            list.Add(d);
        }
        for (int i = vks.Count - 1; i >= 0; i--)
        {
            var u = new INPUT { type = INPUT_KEYBOARD }; u.U.ki.wVk = vks[i]; u.U.ki.dwFlags = KEYEVENTF_KEYUP;
            list.Add(u);
        }
        uint sent = SendInput((uint)list.Count, list.ToArray(), Marshal.SizeOf(typeof(INPUT)));
        if (sent != (uint)list.Count)
            throw new Exception("SendInput(key) incomplete (" + sent + "/" + list.Count + ") err=" + Marshal.GetLastWin32Error());
    }

    static Dictionary<string, object> DoKey(Dictionary<string, object> p)
    {
        EnsureDesktopReady();
        BeginInputScope();
        try
        {
            string combo = GetStr(p, "key", "");
            SendKeyCombo(combo);
            return new Dictionary<string, object> { { "ok", true }, { "key", combo } };
        }
        finally
        {
            EndInputScope();
        }
    }

    static AutomationElement ResolveRef(string refId, Dictionary<string, object> p)
    {
        if (string.IsNullOrWhiteSpace(refId))
            throw new ArgumentException("UI ref must not be empty.");
        long curGen = Interlocked.Read(ref _uiGeneration);
        long? paramGen = (p != null && p.ContainsKey("uiGeneration") && p["uiGeneration"] != null)
            ? (long?)Convert.ToInt64(p["uiGeneration"])
            : null;
        if (paramGen.HasValue && paramGen.Value != curGen)
            throw new InvalidOperationException("Stale UI generation " + paramGen.Value + " (current is " + curGen + "). Re-run observe/inspectUI.");

        int atIdx = refId.IndexOf('@');
        string lookupKey = refId;
        if (atIdx > 0)
        {
            long refGen;
            if (!long.TryParse(refId.Substring(atIdx + 1), out refGen))
                throw new ArgumentException("Malformed UI ref '" + refId + "'.");
            if (refGen != curGen)
                throw new InvalidOperationException("Stale UI ref '" + refId + "' (ref generation " + refGen + " != current " + curGen + "). Re-run observe/inspectUI.");
        }
        else if (paramGen.HasValue)
        {
            lookupKey = refId + "@" + paramGen.Value;
        }
        else
        {
            throw new InvalidOperationException("Untagged UI ref '" + refId + "' rejected (current generation is " + curGen + "). Use ref from latest observe/inspectUI (e.g. 'e1@" + curGen + "').");
        }

        AutomationElement el;
        if (!RefMap.TryGetValue(lookupKey, out el))
            throw new KeyNotFoundException("Unknown UI ref '" + refId + "' for current generation " + curGen + ". Call inspectUI/observe first.");
        return el;
    }

    static void HighlightElement(AutomationElement el)
    {
        try
        {
            var r = el.Current.BoundingRectangle;
            if (!r.IsEmpty)
                NotifyCursor((int)Math.Round(r.X + r.Width / 2), (int)Math.Round(r.Y + r.Height / 2), true);
        }
        catch { }
    }

    static Dictionary<string, object> DoInvoke(Dictionary<string, object> p)
    {
        BeginInputScope();
        try
        {
            string refId = GetStr(p, "ref", "");
            var el = ResolveRef(refId, p);
            HighlightElement(el);
            object patObj;

            try
            {
                if (el.TryGetCurrentPattern(InvokePattern.Pattern, out patObj))
                {
                    ((InvokePattern)patObj).Invoke();
                    return new Dictionary<string, object> { { "ok", true }, { "ref", refId }, { "method", "uia.invoke" } };
                }
                if (el.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out patObj))
                {
                    var ec = (ExpandCollapsePattern)patObj;
                    if (ec.Current.ExpandCollapseState == ExpandCollapseState.Expanded) ec.Collapse();
                    else ec.Expand();
                    return new Dictionary<string, object> { { "ok", true }, { "ref", refId }, { "method", "uia.expandCollapse" } };
                }
                if (el.TryGetCurrentPattern(TogglePattern.Pattern, out patObj))
                {
                    ((TogglePattern)patObj).Toggle();
                    return new Dictionary<string, object> { { "ok", true }, { "ref", refId }, { "method", "uia.toggle" } };
                }
                if (el.TryGetCurrentPattern(SelectionItemPattern.Pattern, out patObj))
                {
                    ((SelectionItemPattern)patObj).Select();
                    return new Dictionary<string, object> { { "ok", true }, { "ref", refId }, { "method", "uia.select" } };
                }
                var r = el.Current.BoundingRectangle;
                if (r.IsEmpty) throw new InvalidOperationException("Element has no invoke pattern and empty bounding rect.");
                int cx = (int)Math.Round(r.X + r.Width / 2);
                int cy = (int)Math.Round(r.Y + r.Height / 2);
                EnsureDesktopReady();
                MoveAbs(cx, cy, true);
                Thread.Sleep(15);
                bool down = false;
                try
                {
                    SendMouseFlags(MOUSEEVENTF_LEFTDOWN);
                    down = true;
                    Thread.Sleep(15);
                }
                finally { if (down) { try { SendMouseFlags(MOUSEEVENTF_LEFTUP); } catch { } } }
                return new Dictionary<string, object> { { "ok", true }, { "ref", refId }, { "method", "fallback.click" }, { "x", cx }, { "y", cy } };
            }
            catch (ElementNotAvailableException)
            {
                throw new InvalidOperationException("UI element for ref '" + refId + "' is no longer available. Re-run observe/inspectUI.");
            }
        }
        finally
        {
            EndInputScope();
        }
    }

    static Dictionary<string, object> DoSetValue(Dictionary<string, object> p)
    {
        BeginInputScope();
        try
        {
            string refId = GetStr(p, "ref", "");
            string value = GetStr(p, "value", "");
            bool replace = GetBool(p, "replace", true);
            var el = ResolveRef(refId, p);
            HighlightElement(el);
            object patObj;

            try
            {
                if (el.TryGetCurrentPattern(ValuePattern.Pattern, out patObj))
                {
                    var vp = (ValuePattern)patObj;
                    if (!vp.Current.IsReadOnly)
                    {
                        vp.SetValue(value);
                        return new Dictionary<string, object> { { "ok", true }, { "ref", refId }, { "method", "uia.valuePattern" } };
                    }
                }
                EnsureDesktopReady();
                var r = el.Current.BoundingRectangle;
                if (!r.IsEmpty)
                {
                    MoveAbs((int)Math.Round(r.X + Math.Min(40, r.Width / 2)), (int)Math.Round(r.Y + Math.Min(40, r.Height / 2)), true);
                    Thread.Sleep(15);
                    bool down = false;
                    try
                    {
                        SendMouseFlags(MOUSEEVENTF_LEFTDOWN);
                        down = true;
                        Thread.Sleep(15);
                    }
                    finally { if (down) { try { SendMouseFlags(MOUSEEVENTF_LEFTUP); } catch { } } }
                    Thread.Sleep(60);
                }
                else
                {
                    try { el.SetFocus(); } catch { }
                }
                if (IsEffectivelyPaused())
                    throw new InvalidOperationException("setValue interrupted by pause.");
                if (replace)
                {
                    SendKeyCombo("Ctrl+A");
                    Thread.Sleep(30);
                }
                if (IsEffectivelyPaused())
                    throw new InvalidOperationException("setValue interrupted by pause.");
                TypeUnicodeRaw(value);
                return new Dictionary<string, object> { { "ok", true }, { "ref", refId }, { "method", "fallback.focusAndType" } };
            }
            catch (ElementNotAvailableException)
            {
                throw new InvalidOperationException("UI element for ref '" + refId + "' is no longer available. Re-run observe/inspectUI.");
            }
        }
        finally
        {
            EndInputScope();
        }
    }

    static void ForceForeground(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero || IsEffectivelyPaused()) return;
        IntPtr fg = GetForegroundWindow();
        uint fgPid = 0;
        uint fgTid = fg != IntPtr.Zero ? GetWindowThreadProcessId(fg, out fgPid) : 0;
        if (fg != IntPtr.Zero)
        {
            var sbFg = new StringBuilder(128);
            GetWindowText(fg, sbFg, 128);
            string fgTitle = sbFg.ToString();
            string fgProc = "";
            if (fgPid != 0) { try { fgProc = Process.GetProcessById((int)fgPid).ProcessName; } catch { } }
            if (fgTitle == "搜索" || fgTitle == "开始" || fgTitle == "Search" || fgTitle == "Start"
                || fgProc.Equals("StartMenuExperienceHost", StringComparison.OrdinalIgnoreCase)
                || fgProc.Equals("SearchHost", StringComparison.OrdinalIgnoreCase))
            {
                BeginInputScope();
                try
                {
                    RECT wr;
                    int dx = 8, dy = 8;
                    if (GetWindowRect(hwnd, out wr) && (wr.Right - wr.Left) > 80)
                    {
                        dx = wr.Left + 48;
                        dy = wr.Top + 14;
                    }
                    MoveAbs(dx, dy, false);
                    Thread.Sleep(20);
                    bool down = false;
                    try
                    {
                        SendMouseFlags(MOUSEEVENTF_LEFTDOWN);
                        down = true;
                        Thread.Sleep(15);
                    }
                    finally { if (down) { try { SendMouseFlags(MOUSEEVENTF_LEFTUP); } catch { } } }
                    Thread.Sleep(180);
                    fg = GetForegroundWindow();
                    fgTid = fg != IntPtr.Zero ? GetWindowThreadProcessId(fg, out fgPid) : 0;
                }
                finally
                {
                    EndInputScope();
                }
            }
        }
        if (IsEffectivelyPaused()) return;
        uint myTid = GetCurrentThreadId();
        bool attached = fgTid != 0 && fgTid != myTid && AttachThreadInput(myTid, fgTid, true);
        try
        {
            ShowWindow(hwnd, 9 /* SW_RESTORE */);
            BringWindowToTop(hwnd);
            SetForegroundWindow(hwnd);
        }
        finally
        {
            if (attached) AttachThreadInput(myTid, fgTid, false);
        }
    }

    static Dictionary<string, object> DoLaunch(Dictionary<string, object> p)
    {
        if (IsEffectivelyPaused())
            throw new InvalidOperationException("Computer is paused. Call resume() before sending actions.");
        string command = GetStr(p, "command", "");
        string args = GetStr(p, "args", "");
        string cwd = GetStr(p, "workingDir", "");
        int waitMs = GetInt(p, "waitMs", 1500);

        var psi = new ProcessStartInfo(command, args) { UseShellExecute = true };
        if (!string.IsNullOrEmpty(cwd)) psi.WorkingDirectory = cwd;
        int pid = 0;
        IntPtr hwnd = IntPtr.Zero;
        using (var proc = Process.Start(psi))
        {
            if (proc != null)
            {
                pid = proc.Id;
                var sw = Stopwatch.StartNew();
                while (sw.ElapsedMilliseconds < waitMs)
                {
                    if (proc.HasExited) break;
                    proc.Refresh();
                    if (proc.MainWindowHandle != IntPtr.Zero)
                    {
                        hwnd = proc.MainWindowHandle;
                        if (!IsEffectivelyPaused())
                        {
                            try { ForceForeground(hwnd); } catch { }
                        }
                        break;
                    }
                    Thread.Sleep(100);
                }
            }
        }
        return new Dictionary<string, object>
        {
            { "ok", true },
            { "pid", pid },
            { "hwnd", "0x" + hwnd.ToString("X") }
        };
    }

    static Encoding GetConsoleFallbackEncoding()
    {
        try { return Encoding.GetEncoding((int)GetOEMCP()); }
        catch { return Encoding.Default; }
    }

    static int TrimIncompleteTrailingUtf8(byte[] data, int offset, int count)
    {
        if (count <= 0) return 0;
        int end = offset + count;
        int cont = 0;
        int pos = end - 1;
        while (pos >= offset && cont < 3 && (data[pos] & 0xC0) == 0x80)
        {
            cont++;
            pos--;
        }
        if (pos < offset) return count;
        byte lead = data[pos];
        if (lead < 0x80) return count;
        int expected = 0;
        if ((lead & 0xE0) == 0xC0) expected = 2;
        else if ((lead & 0xF0) == 0xE0) expected = 3;
        else if ((lead & 0xF8) == 0xF0) expected = 4;
        int actual = end - pos;
        if (expected > 0 && actual < expected)
            return pos - offset;
        return count;
    }

    static string DecodeConsoleLine(byte[] data, int offset, int count, Encoding oemEncoding, bool isCjkOem, bool isTruncatedTail = false)
    {
        if (count <= 0) return "";
        int utf8Count = isTruncatedTail ? TrimIncompleteTrailingUtf8(data, offset, count) : count;
        bool hasHighByte = false;
        for (int i = offset; i < offset + count; i++)
        {
            if (data[i] >= 0x80) { hasHighByte = true; break; }
        }
        if (!hasHighByte) return Encoding.ASCII.GetString(data, offset, count);

        var strictUtf8 = new UTF8Encoding(false, true);
        try
        {
            string s = strictUtf8.GetString(data, offset, utf8Count);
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

    static string DecodeConsoleBytes(byte[] data, bool truncated = false)
    {
        if (data == null || data.Length == 0) return "";
        if (data.Length >= 3 && data[0] == 0xEF && data[1] == 0xBB && data[2] == 0xBF)
        {
            int len = truncated ? TrimIncompleteTrailingUtf8(data, 3, data.Length - 3) : (data.Length - 3);
            return Encoding.UTF8.GetString(data, 3, len);
        }

        uint oemCp = GetOEMCP();
        if (oemCp == 65001)
        {
            int len = truncated ? TrimIncompleteTrailingUtf8(data, 0, data.Length) : data.Length;
            return Encoding.UTF8.GetString(data, 0, len);
        }
        bool isCjkOem = (oemCp == 936 || oemCp == 950 || oemCp == 932 || oemCp == 949);
        Encoding oem = GetConsoleFallbackEncoding();

        var sb = new StringBuilder(data.Length);
        int start = 0;
        for (int i = 0; i < data.Length; i++)
        {
            if (data[i] == (byte)'\n')
            {
                sb.Append(DecodeConsoleLine(data, start, i - start + 1, oem, isCjkOem, false));
                start = i + 1;
            }
        }
        if (start < data.Length)
            sb.Append(DecodeConsoleLine(data, start, data.Length - start, oem, isCjkOem, truncated));
        return sb.ToString();
    }

    static Thread StartPipeDrain(IntPtr hReadPipe, int maxBytes, BoundedDrainResult res)
    {
        var t = new Thread(() =>
        {
            try
            {
                byte[] buf = new byte[8192];
                int captured = 0;
                uint bytesRead;
                while (ReadFile(hReadPipe, buf, (uint)buf.Length, out bytesRead, IntPtr.Zero) && bytesRead > 0)
                {
                    int n = (int)bytesRead;
                    if (captured < maxBytes)
                    {
                        int keep = Math.Min(n, maxBytes - captured);
                        res.Buffer.Write(buf, 0, keep);
                        captured += keep;
                        if (keep < n) res.Truncated = true;
                    }
                    else
                    {
                        res.Truncated = true;
                    }
                }
            }
            catch (Exception ex) { res.Error = ex.Message; }
            finally { CloseHandle(hReadPipe); }
        });
        t.IsBackground = true;
        t.Start();
        return t;
    }

    static Dictionary<string, object> DoExec(Dictionary<string, object> p)
    {
        string command = GetStr(p, "command", "");
        if (string.IsNullOrWhiteSpace(command))
            throw new ArgumentException("command must not be empty.");
        int timeoutMs = Math.Max(1, GetInt(p, "timeoutMs", 15000));
        int maxOutputBytes = Math.Max(4096, GetInt(p, "maxOutputBytes", DEFAULT_MAX_OUTPUT_BYTES));
        string cwd = GetStr(p, "workingDir", "");
        string trimmed = command.Trim('\r', '\n');

        string sysRoot = Environment.GetEnvironmentVariable("SystemRoot") ?? @"C:\Windows";
        string cmdExe = Path.Combine(sysRoot, "System32", "cmd.exe");
        var cmdLine = new StringBuilder("\"" + cmdExe + "\" /d /s /c \"" + trimmed + "\"");

        Interlocked.Increment(ref _activeExecCount);
        IntPtr hJob = IntPtr.Zero;
        IntPtr hStdinRead = IntPtr.Zero, hStdinWrite = IntPtr.Zero;
        IntPtr hStdoutRead = IntPtr.Zero, hStdoutWrite = IntPtr.Zero;
        IntPtr hStderrRead = IntPtr.Zero, hStderrWrite = IntPtr.Zero;
        IntPtr handleListPtr = IntPtr.Zero;
        IntPtr attrList = IntPtr.Zero;
        bool attrInitialized = false;
        bool stdoutOwnedByDrain = false;
        bool stderrOwnedByDrain = false;
        var outDrain = new BoundedDrainResult();
        var errDrain = new BoundedDrainResult();

        try
        {
            hJob = CreateJobObjectW(IntPtr.Zero, null);
            if (hJob == IntPtr.Zero)
                throw new Exception("CreateJobObjectW failed err=" + Marshal.GetLastWin32Error());

            var jinfo = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
            jinfo.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if (!SetInformationJobObject(hJob, JobObjectExtendedLimitInformation, ref jinfo, (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION))))
                throw new Exception("SetInformationJobObject(KILL_ON_JOB_CLOSE) failed err=" + Marshal.GetLastWin32Error());

            var saPipe = new SECURITY_ATTRIBUTES { nLength = Marshal.SizeOf(typeof(SECURITY_ATTRIBUTES)), bInheritHandle = true };
            if (!CreatePipe(out hStdinRead, out hStdinWrite, ref saPipe, 0))
                throw new Exception("CreatePipe(stdin) failed err=" + Marshal.GetLastWin32Error());
            if (!CreatePipe(out hStdoutRead, out hStdoutWrite, ref saPipe, 0))
                throw new Exception("CreatePipe(stdout) failed err=" + Marshal.GetLastWin32Error());
            if (!CreatePipe(out hStderrRead, out hStderrWrite, ref saPipe, 0))
                throw new Exception("CreatePipe(stderr) failed err=" + Marshal.GetLastWin32Error());

            SetHandleInformation(hStdinWrite, HANDLE_FLAG_INHERIT, 0);
            SetHandleInformation(hStdoutRead, HANDLE_FLAG_INHERIT, 0);
            SetHandleInformation(hStderrRead, HANDLE_FLAG_INHERIT, 0);

            // Explicit handle inheritance whitelist prevents concurrent DoExec calls from cross-inheriting pipe ends!
            IntPtr[] childHandles = new[] { hStdinRead, hStdoutWrite, hStderrWrite };
            int handleListBytes = IntPtr.Size * childHandles.Length;
            handleListPtr = Marshal.AllocHGlobal(handleListBytes);
            for (int i = 0; i < childHandles.Length; i++)
                Marshal.WriteIntPtr(handleListPtr, i * IntPtr.Size, childHandles[i]);

            IntPtr listSize = IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref listSize);
            attrList = Marshal.AllocHGlobal(listSize);
            if (!InitializeProcThreadAttributeList(attrList, 1, 0, ref listSize))
                throw new Exception("InitializeProcThreadAttributeList failed err=" + Marshal.GetLastWin32Error());
            attrInitialized = true;
            if (!UpdateProcThreadAttribute(attrList, 0, (IntPtr)PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handleListPtr, (IntPtr)handleListBytes, IntPtr.Zero, IntPtr.Zero))
                throw new Exception("UpdateProcThreadAttribute(HANDLE_LIST) failed err=" + Marshal.GetLastWin32Error());

            var si = new STARTUPINFOEX();
            si.StartupInfo.cb = Marshal.SizeOf(typeof(STARTUPINFOEX));
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW;
            si.StartupInfo.wShowWindow = SW_HIDE;
            si.StartupInfo.hStdInput = hStdinRead;
            si.StartupInfo.hStdOutput = hStdoutWrite;
            si.StartupInfo.hStdError = hStderrWrite;
            si.lpAttributeList = attrList;

            PROCESS_INFORMATION pi;
            uint createFlags = EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | CREATE_NO_WINDOW;
            string effCwd = string.IsNullOrEmpty(cwd) ? null : cwd;
            if (!CreateProcessW(cmdExe, cmdLine, IntPtr.Zero, IntPtr.Zero, true, createFlags, IntPtr.Zero, effCwd, ref si, out pi))
                throw new Exception("CreateProcessW(cmd.exe) failed err=" + Marshal.GetLastWin32Error());

            CloseHandle(hStdinRead); hStdinRead = IntPtr.Zero;
            CloseHandle(hStdinWrite); hStdinWrite = IntPtr.Zero;
            CloseHandle(hStdoutWrite); hStdoutWrite = IntPtr.Zero;
            CloseHandle(hStderrWrite); hStderrWrite = IntPtr.Zero;

            bool resumed = false;
            try
            {
                if (!AssignProcessToJobObject(hJob, pi.hProcess))
                {
                    int err = Marshal.GetLastWin32Error();
                    throw new Exception("AssignProcessToJobObject failed err=" + err);
                }

                Thread tOut = StartPipeDrain(hStdoutRead, maxOutputBytes, outDrain);
                stdoutOwnedByDrain = true;
                Thread tErr = StartPipeDrain(hStderrRead, maxOutputBytes, errDrain);
                stderrOwnedByDrain = true;

                if (ResumeThread(pi.hThread) == uint.MaxValue)
                    throw new Exception("ResumeThread failed err=" + Marshal.GetLastWin32Error());
                resumed = true;

                uint waitRes = WaitForSingleObject(pi.hProcess, (uint)timeoutMs);
                if (waitRes == WAIT_FAILED)
                    throw new Exception("WaitForSingleObject failed err=" + Marshal.GetLastWin32Error());

                bool timedOut = (waitRes == WAIT_TIMEOUT);
                uint rawExit = 0;
                if (!timedOut)
                    GetExitCodeProcess(pi.hProcess, out rawExit);

                // Always terminate entire job tree after exit or timeout (guarantees 0 leaked grandchildren & closes write pipes)
                TerminateJobObject(hJob, timedOut ? 1u : rawExit);
                WaitForSingleObject(pi.hProcess, 1500);

                tOut.Join(2500);
                tErr.Join(2500);

                return new Dictionary<string, object>
                {
                    { "exitCode", timedOut ? -1 : unchecked((int)rawExit) },
                    { "timedOut", timedOut },
                    { "stdout", DecodeConsoleBytes(outDrain.Buffer.ToArray(), outDrain.Truncated) },
                    { "stderr", DecodeConsoleBytes(errDrain.Buffer.ToArray(), errDrain.Truncated) },
                    { "stdoutTruncated", outDrain.Truncated },
                    { "stderrTruncated", errDrain.Truncated }
                };
            }
            catch
            {
                if (!resumed) TerminateProcess(pi.hProcess, 1);
                TerminateJobObject(hJob, 1);
                throw;
            }
            finally
            {
                CloseHandle(pi.hThread);
                CloseHandle(pi.hProcess);
            }
        }
        finally
        {
            if (hStdinRead != IntPtr.Zero) CloseHandle(hStdinRead);
            if (hStdinWrite != IntPtr.Zero) CloseHandle(hStdinWrite);
            if (hStdoutWrite != IntPtr.Zero) CloseHandle(hStdoutWrite);
            if (hStderrWrite != IntPtr.Zero) CloseHandle(hStderrWrite);
            if (!stdoutOwnedByDrain && hStdoutRead != IntPtr.Zero) CloseHandle(hStdoutRead);
            if (!stderrOwnedByDrain && hStderrRead != IntPtr.Zero) CloseHandle(hStderrRead);
            if (attrInitialized) DeleteProcThreadAttributeList(attrList);
            if (attrList != IntPtr.Zero) Marshal.FreeHGlobal(attrList);
            if (handleListPtr != IntPtr.Zero) Marshal.FreeHGlobal(handleListPtr);
            if (hJob != IntPtr.Zero) CloseHandle(hJob);
            outDrain.Buffer.Dispose();
            errDrain.Buffer.Dispose();
            Interlocked.Decrement(ref _activeExecCount);
        }
    }

    static bool ReportAgentReady(int controlPort, string token, string nonce, int actualPort)
    {
        if (controlPort <= 0 || string.IsNullOrEmpty(nonce) || actualPort <= 0) return false;
        for (int attempt = 0; attempt < 5; attempt++)
        {
            try
            {
                using (var c = new TcpClient())
                {
                    var ar = c.BeginConnect(IPAddress.Loopback, controlPort, null, null);
                    if (!ar.AsyncWaitHandle.WaitOne(1000)) { Thread.Sleep(100); continue; }
                    c.EndConnect(ar);
                    c.NoDelay = true;
                    c.ReceiveTimeout = 2000;
                    c.SendTimeout = 2000;
                    using (var s = c.GetStream())
                    using (var w = new StreamWriter(s, new UTF8Encoding(false)) { AutoFlush = true })
                    using (var r = new StreamReader(s, Encoding.UTF8))
                    {
                        var req = new Dictionary<string, object>
                        {
                            { "token", token },
                            { "method", "agentReady" },
                            { "params", new Dictionary<string, object>
                                {
                                    { "nonce", nonce },
                                    { "agentPort", actualPort },
                                    { "sessionId", _cachedSessionId }
                                }
                            }
                        };
                        w.WriteLine(GetJson().Serialize(req));
                        string line = ReadBoundedLine(c, r, 65536, 2000, 2000);
                        if (!string.IsNullOrEmpty(line) && line.Contains("\"ok\":true")) return true;
                    }
                }
            }
            catch { }
            Thread.Sleep(100);
        }
        return false;
    }

    static Dictionary<string, object> Handle(Dictionary<string, object> req, string expectedToken, int myGen)
    {
        if (Thread.VolatileRead(ref _generation) != myGen)
            throw new ObjectDisposedException("Listener generation rotated.");
        string tok = GetStr(req, "token", "");
        if (!FixedTimeEquals(tok, expectedToken)) throw new UnauthorizedAccessException("Invalid token");
        string method = GetStr(req, "method", "");
        var p = req.ContainsKey("params") && req["params"] is Dictionary<string, object>
            ? (Dictionary<string, object>)req["params"]
            : new Dictionary<string, object>();

        // Control commands and shell exec do NOT acquire SyncLock so long-running exec never blocks pause/resume/ping!
        switch (method)
        {
            case "ping": return DoPing();
            case "pause": return DoPause(p);
            case "resume": return DoResume(p);
            case "setCursorOverlay":
                _cursorOverlayEnabled = GetBool(p, "enabled", true);
                if (!_cursorOverlayEnabled) HideCursor();
                return new Dictionary<string, object> { { "cursorOverlay", _cursorOverlayEnabled } };
            case "shutdown":
                HideCursor();
                if (!_watchMode)
                {
                    _running = false;
                    var cur = _activeListener;
                    if (cur != null) { try { cur.Stop(); } catch { } }
                }
                return new Dictionary<string, object> { { "ok", true }, { "watchMode", _watchMode } };
            case "exec":
                return DoExec(p);
        }

        lock (SyncLock)
        {
            if (Thread.VolatileRead(ref _generation) != myGen)
                throw new ObjectDisposedException("Listener generation rotated.");
            switch (method)
            {
                case "observe": return DoObserve(p);
                case "screenshot": return DoScreenshot(p);
                case "listWindows": return new Dictionary<string, object> { { "windows", DoListWindows() } };
                case "inspectUI": return DoInspectUI(p);
                case "click": return DoClick(p, false);
                case "doubleClick": return DoClick(p, true);
                case "move": return DoMove(p);
                case "drag": return DoDrag(p);
                case "scroll": return DoScroll(p);
                case "type": return DoType(p);
                case "key": return DoKey(p);
                case "invoke": return DoInvoke(p);
                case "setValue": return DoSetValue(p);
                case "launch": return DoLaunch(p);
                default: throw new NotSupportedException("Unknown method: " + method);
            }
        }
    }

    static void HandleClientConnection(TcpClient client, string expectedToken, int myGen)
    {
        try
        {
            using (client)
            {
                client.NoDelay = true;
                client.ReceiveTimeout = AUTH_FIRST_FRAME_MS;
                client.SendTimeout = 30000;
                using (var stream = client.GetStream())
                using (var reader = new StreamReader(stream, Encoding.UTF8))
                using (var writer = new StreamWriter(stream, new UTF8Encoding(false)) { AutoFlush = true })
                {
                    var json = GetJson();
                    bool authenticated = false;
                    string line;
                    while (_running && Thread.VolatileRead(ref _generation) == myGen
                        && (line = ReadBoundedLine(client, reader, MAX_RPC_LINE_CHARS, authenticated ? IDLE_KEEPALIVE_MS : AUTH_FIRST_FRAME_MS, MAX_FRAME_DEADLINE_MS)) != null)
                    {
                        if (string.IsNullOrWhiteSpace(line)) continue;
                        var resp = new Dictionary<string, object>();
                        bool closeAfterReply = false;
                        try
                        {
                            var req = json.Deserialize<Dictionary<string, object>>(line);
                            if (req == null) throw new ArgumentException("Empty JSON object.");
                            resp["ok"] = true;
                            resp["result"] = Handle(req, expectedToken, myGen);
                            authenticated = true;
                        }
                        catch (UnauthorizedAccessException ex)
                        {
                            resp["ok"] = false;
                            resp["error"] = ex.GetType().Name + ": " + ex.Message;
                            closeAfterReply = !authenticated;
                        }
                        catch (Exception ex)
                        {
                            resp["ok"] = false;
                            resp["error"] = ex.GetType().Name + ": " + ex.Message;
                        }
                        writer.WriteLine(json.Serialize(resp));
                        if (closeAfterReply) break;
                    }
                }
            }
        }
        catch (IOException) { }
        catch (SocketException) { }
        catch (ObjectDisposedException) { }
        catch (TimeoutException) { }
        catch { }
        finally
        {
            lock (ActiveClients) ActiveClients.Remove(client);
        }
    }

    static void RetireListener(TcpListener listener)
    {
        try { listener.Stop(); } catch { }
        var retiredClients = new List<TcpClient>();
        lock (ActiveClients)
        {
            int current = Thread.VolatileRead(ref _generation);
            foreach (var entry in ActiveClients)
            {
                if (entry.Value != current) retiredClients.Add(entry.Key);
            }
        }
        foreach (var client in retiredClients)
        {
            try { client.Close(); } catch { }
        }
    }

    static void ServeListener(TcpListener listener, string expectedToken, int myGen)
    {
        while (_running && Thread.VolatileRead(ref _generation) == myGen)
        {
            TcpClient client;
            try
            {
                client = listener.AcceptTcpClient();
            }
            catch (SocketException)
            {
                if (!_running || Thread.VolatileRead(ref _generation) != myGen) break;
                Thread.Sleep(5);
                continue;
            }
            catch (ObjectDisposedException)
            {
                break;
            }

            lock (ActiveClients)
            {
                if (_running && Thread.VolatileRead(ref _generation) == myGen && ActiveClients.Count < MAX_CONCURRENT_CONNS)
                {
                    ActiveClients.Add(client, myGen);
                    if (ThreadPool.QueueUserWorkItem(_ => HandleClientConnection(client, expectedToken, myGen)))
                        continue;
                    ActiveClients.Remove(client);
                }
            }
            try { client.Close(); } catch { }
        }
    }

    static void RunWatchLoop(string bootPath)
    {
        _watchMode = true;
        string activeNonce = "";
        int activePort = 0;
        TcpListener activeListener = null;
        Thread serveThread = null;

        while (_running)
        {
            try
            {
                if (File.Exists(bootPath))
                {
                    string raw = File.ReadAllText(bootPath, Encoding.UTF8).Trim();
                    if (!string.IsNullOrEmpty(raw))
                    {
                        var cfg = GetJson().Deserialize<Dictionary<string, object>>(raw);
                        if (cfg != null)
                        {
                            string nonce = GetStr(cfg, "nonce", "");
                            int reqPort = GetInt(cfg, "agentPort", 0);
                            int ctrlPort = GetInt(cfg, "controlPort", 0);
                            string tok = GetStr(cfg, "token", "");
                            string wsDir = GetStr(cfg, "workspaceDir", "");
                            if (!string.IsNullOrEmpty(nonce) && nonce != activeNonce && reqPort >= 0 && !string.IsNullOrEmpty(tok))
                            {
                                if (activeListener != null && reqPort > 0 && reqPort == activePort)
                                {
                                    Interlocked.Increment(ref _generation);
                                    RetireListener(activeListener);
                                    activeListener = null;
                                    _activeListener = null;
                                    activePort = 0;
                                    activeNonce = "";
                                    if (serveThread != null) { serveThread.Join(2000); serveThread = null; }
                                }

                                // Bind requested port (or :0 for zero-TOCTOU dynamic port); fallback to :0 on conflict!
                                TcpListener newListener = null;
                                try
                                {
                                    newListener = new TcpListener(IPAddress.Loopback, reqPort > 0 ? reqPort : 0);
                                    newListener.Server.ExclusiveAddressUse = true;
                                    newListener.Start();
                                }
                                catch
                                {
                                    if (newListener != null) { try { newListener.Stop(); } catch { } }
                                    newListener = null;
                                    try
                                    {
                                        newListener = new TcpListener(IPAddress.Loopback, 0);
                                        newListener.Server.ExclusiveAddressUse = true;
                                        newListener.Start();
                                    }
                                    catch
                                    {
                                        if (newListener != null) { try { newListener.Stop(); } catch { } }
                                        newListener = null;
                                    }
                                }

                                if (newListener != null)
                                {
                                    int boundPort = ((IPEndPoint)newListener.LocalEndpoint).Port;
                                    int newGen = Interlocked.Increment(ref _generation);
                                    if (activeListener != null)
                                    {
                                        RetireListener(activeListener);
                                        activeListener = null;
                                    }
                                    if (serveThread != null) { serveThread.Join(2000); serveThread = null; }

                                    lock (SyncLock)
                                    {
                                        lock (InputStateLock)
                                        {
                                            _manualPaused = false;
                                            _takeoverLeaseId = "";
                                        }
                                        _token = tok;
                                        _workspaceDir = wsDir;
                                        Interlocked.Add(ref _uiGeneration, 10);
                                        RefMap.Clear();
                                    }
                                    HideCursor();

                                    activeNonce = nonce;
                                    activePort = boundPort;
                                    activeListener = newListener;
                                    _activeListener = newListener;
                                    string boundTok = tok;
                                    serveThread = new Thread(() =>
                                    {
                                        try { ServeListener(newListener, boundTok, newGen); }
                                        catch { }
                                        finally { try { newListener.Stop(); } catch { } }
                                    });
                                    serveThread.IsBackground = true;
                                    serveThread.Start();

                                    // Report actual bound port back to Host control port (zero-TOCTOU handshake!)
                                    if (ctrlPort > 0)
                                    {
                                        string nCopy = nonce;
                                        ThreadPool.QueueUserWorkItem(_ => ReportAgentReady(ctrlPort, boundTok, nCopy, boundPort));
                                    }
                                }
                            }
                        }
                    }
                }
            }
            catch { }
            Thread.Sleep(100);
        }
        if (activeListener != null) try { activeListener.Stop(); } catch { }
    }

    static void Main(string[] args)
    {
        SetProcessDPIAware();
        if (args.Length < 2) return;

        bool createdNew;
        using (var singleInstance = new Mutex(true, "Local\\AgySessionAgent_SingleInstance", out createdNew))
        {
            if (args[0] == "--watch")
            {
                if (!createdNew) return;
                StartCursorOverlayThread();
                RunWatchLoop(args[1]);
                return;
            }

            StartCursorOverlayThread();
            int port = int.Parse(args[0]);
            _token = args[1];
            if (args.Length >= 3) _workspaceDir = args[2];
            int gen = Interlocked.Increment(ref _generation);
            var listener = new TcpListener(IPAddress.Loopback, port);
            listener.Server.ExclusiveAddressUse = true;
            listener.Start();
            _activeListener = listener;
            try { ServeListener(listener, _token, gen); }
            finally { try { listener.Stop(); } catch { } }
        }
    }
}
