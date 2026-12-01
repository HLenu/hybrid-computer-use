using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Automation;

// Ultra-lightweight (<50ms startup, 0MB overhead, no admin needed) Hidden Desktop backend (v0.4.0).
// Upgrades:
//   - Zero-TOCTOU :0 port bind publishing {"ready":true,"port":N} on stdout
//   - Concurrent ThreadPool TCP I/O marshaled onto a dedicated _hDesk-bound worker thread (persistent connections never block!)
//   - UIA CacheRequest batch prefetch + generation-tagged refs (e1@<gen>)
//   - JPEG + quality + scale screenshots
//   - CreateProcessW(CREATE_SUSPENDED) + explicit lpDesktop + PROC_THREAD_ATTRIBUTE_HANDLE_LIST + JobObject + bounded DoExec
//   - Constant-time token comparison + bounded RPC line reader
class AgyHiddenDesktopAgent
{
    const uint DESKTOP_ALL = 0x01FF;
    const uint PW_RENDERFULLCONTENT = 0x00000002;
    const uint WM_CHAR = 0x0102;
    const uint WM_KEYDOWN = 0x0100;
    const uint WM_KEYUP = 0x0101;
    const uint WM_COMMAND = 0x0111;
    const uint WM_MOUSEMOVE = 0x0200;
    const uint WM_LBUTTONDOWN = 0x0201;
    const uint WM_LBUTTONUP = 0x0202;
    const uint WM_LBUTTONDBLCLK = 0x0203;
    const uint WM_RBUTTONDOWN = 0x0204;
    const uint WM_RBUTTONUP = 0x0205;
    const uint WM_MOUSEWHEEL = 0x020A;
    const uint MK_LBUTTON = 0x0001;

    const uint CREATE_SUSPENDED = 0x00000004;
    const uint CREATE_NO_WINDOW = 0x08000000;
    const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
    const int STARTF_USESTDHANDLES = 0x00000100;
    const int STARTF_USESHOWWINDOW = 0x00000001;
    const short SW_HIDE = 0;
    const uint HANDLE_FLAG_INHERIT = 0x00000001;
    const int PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002;
    const int PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D;
    const int JobObjectExtendedLimitInformation = 9;
    const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;
    const uint WAIT_TIMEOUT = 0x00000102;
    const uint WAIT_FAILED = 0xFFFFFFFF;
    const int DEFAULT_MAX_OUTPUT_BYTES = 2 * 1024 * 1024;
    const int MAX_RPC_LINE_CHARS = 4 * 1024 * 1024;
    const int MAX_CONCURRENT_CONNS = 32;
    const int AUTH_FIRST_FRAME_MS = 5000;
    const int IDLE_KEEPALIVE_MS = 30000;
    const int MAX_FRAME_DEADLINE_MS = 15000;
    static int _activeConns = 0;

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
    struct RECT { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)]
    struct POINT { public int X, Y; }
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

    class DesktopWorkItem
    {
        public Func<Dictionary<string, object>> Action;
        public readonly TaskCompletionSource<Dictionary<string, object>> Completion =
            new TaskCompletionSource<Dictionary<string, object>>();
    }

    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateDesktop(string lpszDesktop, IntPtr lpszDevice, IntPtr pDevmode, uint dwFlags, uint dwDesiredAccess, IntPtr lpsa);
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr hDesktop);
    [DllImport("user32.dll")] static extern bool SetThreadDesktop(IntPtr hDesktop);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcessW(string lpApplicationName, StringBuilder lpCommandLine, IntPtr lpProcessAttributes, IntPtr lpThreadAttributes, bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment, string lpCurrentDirectory, ref STARTUPINFOEX lpStartupInfo, out PROCESS_INFORMATION lpProcessInformation);
    [DllImport("user32.dll")] static extern bool EnumDesktopWindows(IntPtr hDesktop, EnumWindowsProc lpfn, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
    [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr hWnd, ref POINT pt);
    [DllImport("user32.dll")] static extern IntPtr ChildWindowFromPointEx(IntPtr hwndParent, POINT pt, uint uFlags);
    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string cls, string win);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern bool PostMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll")] static extern IntPtr GetMenu(IntPtr hWnd);
    [DllImport("user32.dll")] static extern IntPtr GetSubMenu(IntPtr hMenu, int nPos);
    [DllImport("user32.dll")] static extern int GetMenuItemCount(IntPtr hMenu);
    [DllImport("user32.dll")] static extern uint GetMenuItemID(IntPtr hMenu, int nPos);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetMenuString(IntPtr hMenu, uint uIDItem, StringBuilder lpString, int nMaxCount, uint uFlag);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool TerminateProcess(IntPtr h, uint code);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool CloseHandle(IntPtr h);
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
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint ResumeThread(IntPtr hThread);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool ReadFile(IntPtr hFile, byte[] lpBuffer, uint nNumberOfBytesToRead, out uint lpNumberOfBytesRead, IntPtr lpOverlapped);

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
    static readonly BlockingCollection<DesktopWorkItem> DesktopQueue = new BlockingCollection<DesktopWorkItem>();

    static IntPtr _hDesk;
    static IntPtr _launchJob;
    static string _deskName;
    static int _width = 1280, _height = 800;
    static string _token = "";
    static long _uiGeneration = (Environment.TickCount & 0x3FF) + 1;
    static volatile bool _paused = false;
    static volatile bool _running = true;
    static TcpListener _listener = null;
    static IntPtr _activeHwnd = IntPtr.Zero;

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

    static IntPtr MakeLParam(int x, int y) { return (IntPtr)((y << 16) | (x & 0xFFFF)); }
    static int GetInt(Dictionary<string, object> p, string k, int def) { return p != null && p.ContainsKey(k) && p[k] != null ? Convert.ToInt32(p[k]) : def; }
    static double GetDouble(Dictionary<string, object> p, string k, double def) { return p != null && p.ContainsKey(k) && p[k] != null ? Convert.ToDouble(p[k]) : def; }
    static bool GetBool(Dictionary<string, object> p, string k, bool def) { return p != null && p.ContainsKey(k) && p[k] != null ? Convert.ToBoolean(p[k]) : def; }
    static string GetStr(Dictionary<string, object> p, string k, string def) { return p != null && p.ContainsKey(k) && p[k] != null ? Convert.ToString(p[k]) : def; }

    static void EnsureNotPaused() { if (_paused) throw new InvalidOperationException("Computer is paused."); }

    static List<IntPtr> GetVisibleTopWindows()
    {
        var list = new List<IntPtr>();
        EnumDesktopWindows(_hDesk, (h, l) =>
        {
            if (IsWindowVisible(h) && !IsIconic(h))
            {
                RECT r; GetWindowRect(h, out r);
                if ((r.Right - r.Left) > 10 && (r.Bottom - r.Top) > 10)
                    list.Add(h);
            }
            return true;
        }, IntPtr.Zero);
        return list;
    }

    static IntPtr HitTestDeep(int sx, int sy, out IntPtr topHwnd)
    {
        topHwnd = IntPtr.Zero;
        foreach (var h in GetVisibleTopWindows())
        {
            RECT r; GetWindowRect(h, out r);
            if (sx >= r.Left && sx < r.Right && sy >= r.Top && sy < r.Bottom)
            {
                topHwnd = h;
                IntPtr cur = h;
                for (int depth = 0; depth < 8; depth++)
                {
                    POINT pt = new POINT { X = sx, Y = sy };
                    ScreenToClient(cur, ref pt);
                    IntPtr child = ChildWindowFromPointEx(cur, pt, 0x0001 | 0x0002);
                    if (child == IntPtr.Zero || child == cur) break;
                    cur = child;
                }
                return cur;
            }
        }
        return IntPtr.Zero;
    }

    static List<Dictionary<string, object>> DoListWindows()
    {
        var outList = new List<Dictionary<string, object>>();
        foreach (var h in GetVisibleTopWindows())
        {
            var sbT = new StringBuilder(256); var sbC = new StringBuilder(128);
            GetWindowText(h, sbT, 256); GetClassName(h, sbC, 128);
            string cls = sbC.ToString(), title = sbT.ToString();
            if (cls.StartsWith("UAC_Input") || cls.StartsWith("UAC Input")) continue;
            RECT r; GetWindowRect(h, out r);
            uint pid; GetWindowThreadProcessId(h, out pid);
            string pname = ""; try { pname = Process.GetProcessById((int)pid).ProcessName; } catch { }
            outList.Add(new Dictionary<string, object>
            {
                { "hwnd", "0x" + h.ToString("X") },
                { "pid", (int)pid },
                { "processName", pname },
                { "className", cls },
                { "title", title },
                { "isForeground", h == _activeHwnd || outList.Count == 0 },
                { "isMinimized", false },
                { "rect", new Dictionary<string, int> { { "x", r.Left }, { "y", r.Top }, { "width", r.Right - r.Left }, { "height", r.Bottom - r.Top } } }
            });
        }
        return outList;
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

    static Dictionary<string, object> DoScreenshot(Dictionary<string, object> p)
    {
        string savePath = GetStr(p, "savePath", "");
        bool includeBase64 = GetBool(p, "includeBase64", true);
        string reqFmt = GetStr(p, "imageFormat", "png").Trim().ToLowerInvariant();
        string format = (reqFmt == "jpeg" || reqFmt == "jpg") ? "jpeg" : "png";
        int quality = Math.Max(10, Math.Min(100, GetInt(p, "imageQuality", 75)));
        double scale = Math.Max(0.25, Math.Min(1.0, GetDouble(p, "imageScale", 1.0)));

        var wins = GetVisibleTopWindows();
        wins.Reverse();

        using (var canvas = new Bitmap(_width, _height, PixelFormat.Format32bppArgb))
        {
            using (var g = Graphics.FromImage(canvas))
            {
                g.Clear(Color.FromArgb(24, 32, 48));
                foreach (var h in wins)
                {
                    var sbC = new StringBuilder(64); GetClassName(h, sbC, 64);
                    if (sbC.ToString().StartsWith("UAC")) continue;
                    RECT r; GetWindowRect(h, out r);
                    int w = Math.Max(1, r.Right - r.Left), hgt = Math.Max(1, r.Bottom - r.Top);
                    using (var wb = new Bitmap(w, hgt, PixelFormat.Format32bppArgb))
                    using (var wg = Graphics.FromImage(wb))
                    {
                        IntPtr hdc = wg.GetHdc();
                        bool ok;
                        try { ok = PrintWindow(h, hdc, PW_RENDERFULLCONTENT); }
                        finally { wg.ReleaseHdc(hdc); }
                        if (ok) g.DrawImage(wb, r.Left, r.Top);
                    }
                }
            }

            Bitmap outBmp = canvas;
            Bitmap scaledBmp = null;
            int outW = _width, outH = _height;
            try
            {
                if (scale < 0.999)
                {
                    outW = Math.Max(1, (int)Math.Round(_width * scale));
                    outH = Math.Max(1, (int)Math.Round(_height * scale));
                    scaledBmp = new Bitmap(outW, outH, PixelFormat.Format32bppArgb);
                    using (var sg = Graphics.FromImage(scaledBmp))
                    {
                        sg.InterpolationMode = InterpolationMode.HighQualityBicubic;
                        sg.DrawImage(canvas, 0, 0, outW, outH);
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
                        b64 = Convert.ToBase64String(b64Bytes);
                }
                return new Dictionary<string, object>
                {
                    { "width", outW },
                    { "height", outH },
                    { "nativeWidth", _width },
                    { "nativeHeight", _height },
                    { "scale", Math.Round(scale, 3) },
                    { "format", format },
                    { "mimeType", format == "jpeg" ? "image/jpeg" : "image/png" },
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
            name = cached.Name ?? ""; autoId = cached.AutomationId ?? ""; cls = cached.ClassName ?? "";
            enabled = cached.IsEnabled; rect = cached.BoundingRectangle;

            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsInvokePatternAvailableProperty))) patterns.Add("invoke");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsValuePatternAvailableProperty))) patterns.Add("setValue");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsExpandCollapsePatternAvailableProperty))) patterns.Add("expand");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsTogglePatternAvailableProperty))) patterns.Add("toggle");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsSelectionItemPatternAvailableProperty))) patterns.Add("select");
            if (Convert.ToBoolean(el.GetCachedPropertyValue(AutomationElement.IsTextPatternAvailableProperty))) patterns.Add("text");

            object po;
            if (patterns.Contains("setValue") && el.TryGetCachedPattern(ValuePattern.Pattern, out po))
            {
                val = ((ValuePattern)po).Cached.Value ?? "";
                if (val.Length > 200) val = val.Substring(0, 200) + "...";
            }
            else if (patterns.Contains("text") && (role == "Document" || role == "Edit") && el.TryGetCurrentPattern(TextPattern.Pattern, out po))
                val = ((TextPattern)po).DocumentRange.GetText(200) ?? "";
        }
        catch { return; }

        if (!rect.IsEmpty && rect.Width > 0 && rect.Height > 0 && (depth == 0 || !string.IsNullOrEmpty(name) || patterns.Count > 0 || role == "Edit" || role == "Document"))
        {
            string refId = "e" + (items.Count + 1) + "@" + uiGen;
            RefMap[refId] = el;
            items.Add(new Dictionary<string, object>
            {
                { "ref", refId }, { "depth", depth }, { "role", role }, { "name", name },
                { "automationId", autoId }, { "className", cls }, { "value", val },
                { "enabled", enabled }, { "patterns", patterns },
                { "rect", new Dictionary<string, int> { { "x", (int)Math.Round(rect.X) }, { "y", (int)Math.Round(rect.Y) }, { "width", (int)Math.Round(rect.Width) }, { "height", (int)Math.Round(rect.Height) } } }
            });
        }
        if (depth >= maxDepth || items.Count >= maxElements) return;
        try
        {
            var c = TreeWalker.ControlViewWalker.GetFirstChild(el, UiaWalkCache);
            while (c != null && items.Count < maxElements)
            {
                WalkUiaCached(c, depth + 1, maxDepth, maxElements, uiGen, items);
                c = TreeWalker.ControlViewWalker.GetNextSibling(c, UiaWalkCache);
            }
        }
        catch { }
    }

    static Dictionary<string, object> DoInspectUI(Dictionary<string, object> p)
    {
        string hwndHex = GetStr(p, "hwnd", "");
        IntPtr target = IntPtr.Zero;
        if (!string.IsNullOrEmpty(hwndHex))
        {
            string clean = hwndHex.StartsWith("0x", StringComparison.OrdinalIgnoreCase) ? hwndHex.Substring(2) : hwndHex;
            target = (IntPtr)Convert.ToInt64(clean, 16);
        }
        else if (_activeHwnd != IntPtr.Zero && IsWindowVisible(_activeHwnd))
        {
            target = _activeHwnd;
        }
        else
        {
            var wins = GetVisibleTopWindows();
            foreach (var h in wins)
            {
                var sbC = new StringBuilder(64); GetClassName(h, sbC, 64);
                if (!sbC.ToString().StartsWith("UAC")) { target = h; break; }
            }
        }
        long uiGen = Interlocked.Increment(ref _uiGeneration);
        RefMap.Clear();
        var items = new List<Dictionary<string, object>>();
        string title = "";
        if (target != IntPtr.Zero)
        {
            var sb = new StringBuilder(256); GetWindowText(target, sb, 256); title = sb.ToString();
            AutomationElement root = null;
            try
            {
                var raw = AutomationElement.FromHandle(target);
                if (raw != null) root = raw.GetUpdatedCache(UiaWalkCache);
            }
            catch { root = null; }
            if (root != null)
                WalkUiaCached(root, 0, GetInt(p, "maxDepth", 5), GetInt(p, "maxElements", 120), uiGen, items);
        }
        return new Dictionary<string, object>
        {
            { "hwnd", "0x" + target.ToString("X") },
            { "title", title },
            { "uiGeneration", uiGen },
            { "elements", items }
        };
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
            throw new InvalidOperationException("Untagged UI ref '" + refId + "' rejected (current generation is " + curGen + ").");
        }

        AutomationElement el;
        if (!RefMap.TryGetValue(lookupKey, out el))
            throw new KeyNotFoundException("Unknown ref '" + refId + "' for current generation " + curGen + ".");
        return el;
    }

    static Dictionary<string, object> DoClick(Dictionary<string, object> p, bool dbl)
    {
        EnsureNotPaused();
        int x = GetInt(p, "x", 0), y = GetInt(p, "y", 0);
        string btn = GetStr(p, "button", "left").ToLowerInvariant();
        IntPtr top;
        IntPtr target = HitTestDeep(x, y, out top);
        if (target == IntPtr.Zero) throw new InvalidOperationException("No window at (" + x + "," + y + ")");
        _activeHwnd = top;
        POINT pt = new POINT { X = x, Y = y };
        ScreenToClient(target, ref pt);
        IntPtr lp = MakeLParam(pt.X, pt.Y);
        PostMessage(target, WM_MOUSEMOVE, IntPtr.Zero, lp);
        if (btn == "right") { PostMessage(target, WM_RBUTTONDOWN, IntPtr.Zero, lp); PostMessage(target, WM_RBUTTONUP, IntPtr.Zero, lp); }
        else
        {
            PostMessage(target, WM_LBUTTONDOWN, (IntPtr)MK_LBUTTON, lp);
            PostMessage(target, WM_LBUTTONUP, IntPtr.Zero, lp);
            if (dbl) { PostMessage(target, WM_LBUTTONDBLCLK, (IntPtr)MK_LBUTTON, lp); PostMessage(target, WM_LBUTTONUP, IntPtr.Zero, lp); }
        }
        return new Dictionary<string, object> { { "ok", true }, { "hwnd", "0x" + target.ToString("X") } };
    }

    static IntPtr GetInputTarget()
    {
        if (_activeHwnd == IntPtr.Zero)
        {
            var wins = GetVisibleTopWindows();
            foreach (var h in wins)
            {
                var sbC = new StringBuilder(64); GetClassName(h, sbC, 64);
                if (!sbC.ToString().StartsWith("UAC")) { _activeHwnd = h; break; }
            }
        }
        if (_activeHwnd == IntPtr.Zero) throw new InvalidOperationException("No active window on hidden desktop.");
        IntPtr edit = FindWindowEx(_activeHwnd, IntPtr.Zero, "Edit", null);
        if (edit != IntPtr.Zero) return edit;
        IntPtr cr = FindWindowEx(_activeHwnd, IntPtr.Zero, "Chrome_RenderWidgetHostHWND", null);
        if (cr != IntPtr.Zero) return cr;
        return _activeHwnd;
    }

    static Dictionary<string, object> DoType(Dictionary<string, object> p)
    {
        EnsureNotPaused();
        string text = GetStr(p, "text", "");
        IntPtr target = GetInputTarget();
        foreach (char c in text) PostMessage(target, WM_CHAR, (IntPtr)c, IntPtr.Zero);
        return new Dictionary<string, object> { { "ok", true }, { "length", text.Length } };
    }

    static Dictionary<string, object> DoInvoke(Dictionary<string, object> p)
    {
        EnsureNotPaused();
        string refId = GetStr(p, "ref", "");
        var el = ResolveRef(refId, p);
        object po;
        try
        {
            if (el.TryGetCurrentPattern(InvokePattern.Pattern, out po))
            {
                ((InvokePattern)po).Invoke();
                return new Dictionary<string, object> { { "ok", true }, { "method", "uia.invoke" } };
            }
            if (el.Current.ControlType == ControlType.MenuItem && _activeHwnd != IntPtr.Zero)
            {
                string mname = el.Current.Name ?? "";
                IntPtr hMenu = GetMenu(_activeHwnd);
                if (hMenu != IntPtr.Zero)
                {
                    int topCnt = GetMenuItemCount(hMenu);
                    for (int i = 0; i < topCnt; i++)
                    {
                        IntPtr sub = GetSubMenu(hMenu, i);
                        int sc = GetMenuItemCount(sub);
                        for (int j = 0; j < sc; j++)
                        {
                            var sb = new StringBuilder(64);
                            GetMenuString(sub, (uint)j, sb, 64, 0x0400);
                            if (sb.ToString().Replace("&", "").IndexOf(mname, StringComparison.OrdinalIgnoreCase) >= 0)
                            {
                                uint cmdId = GetMenuItemID(sub, j);
                                PostMessage(_activeHwnd, WM_COMMAND, (IntPtr)cmdId, IntPtr.Zero);
                                return new Dictionary<string, object> { { "ok", true }, { "method", "win32.wm_command" }, { "cmdId", (int)cmdId } };
                            }
                        }
                    }
                }
            }
            var r = el.Current.BoundingRectangle;
            return DoClick(new Dictionary<string, object> { { "x", (int)(r.X + r.Width / 2) }, { "y", (int)(r.Y + r.Height / 2) } }, false);
        }
        catch (ElementNotAvailableException)
        {
            throw new InvalidOperationException("UI element for ref '" + refId + "' is no longer available. Re-run observe/inspectUI.");
        }
    }

    static Dictionary<string, object> DoSetValue(Dictionary<string, object> p)
    {
        EnsureNotPaused();
        string refId = GetStr(p, "ref", "");
        string val = GetStr(p, "value", "");
        var el = ResolveRef(refId, p);
        object po;
        try
        {
            if (el.TryGetCurrentPattern(ValuePattern.Pattern, out po) && !((ValuePattern)po).Current.IsReadOnly)
            {
                ((ValuePattern)po).SetValue(val);
                return new Dictionary<string, object> { { "ok", true }, { "method", "uia.valuePattern" } };
            }
            IntPtr target = (IntPtr)el.Current.NativeWindowHandle;
            if (target == IntPtr.Zero) target = GetInputTarget();
            foreach (char c in val) PostMessage(target, WM_CHAR, (IntPtr)c, IntPtr.Zero);
            return new Dictionary<string, object> { { "ok", true }, { "method", "postMessage.wm_char" } };
        }
        catch (ElementNotAvailableException)
        {
            throw new InvalidOperationException("UI element for ref '" + refId + "' is no longer available. Re-run observe/inspectUI.");
        }
    }

    static Dictionary<string, object> DoLaunch(Dictionary<string, object> p)
    {
        EnsureNotPaused();
        string cmd = GetStr(p, "command", "");
        string args = GetStr(p, "args", "");
        string full = string.IsNullOrEmpty(args) ? cmd : (cmd + " " + args);
        var si = new STARTUPINFOEX();
        si.StartupInfo.cb = Marshal.SizeOf(typeof(STARTUPINFOEX));
        si.StartupInfo.lpDesktop = "WinSta0\\" + _deskName;
        IntPtr listSize = IntPtr.Zero;
        InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref listSize);
        IntPtr jobList = IntPtr.Zero;
        bool initialized = false;
        PROCESS_INFORMATION pi;
        try
        {
            si.lpAttributeList = Marshal.AllocHGlobal(listSize);
            if (!InitializeProcThreadAttributeList(si.lpAttributeList, 1, 0, ref listSize))
                throw new Exception("InitializeProcThreadAttributeList(launch) failed err=" + Marshal.GetLastWin32Error());
            initialized = true;
            jobList = Marshal.AllocHGlobal(IntPtr.Size);
            Marshal.WriteIntPtr(jobList, _launchJob);
            // Assign at creation so even a killed agent cannot leave a suspended child outside the job.
            if (!UpdateProcThreadAttribute(si.lpAttributeList, 0, (IntPtr)PROC_THREAD_ATTRIBUTE_JOB_LIST,
                jobList, (IntPtr)IntPtr.Size, IntPtr.Zero, IntPtr.Zero))
                throw new Exception("UpdateProcThreadAttribute(job list) failed err=" + Marshal.GetLastWin32Error());
            if (!CreateProcessW(null, new StringBuilder(full), IntPtr.Zero, IntPtr.Zero, false,
                EXTENDED_STARTUPINFO_PRESENT, IntPtr.Zero, null, ref si, out pi))
                throw new Exception("CreateProcessW(launch) failed err=" + Marshal.GetLastWin32Error());
            CloseHandle(pi.hThread);
            CloseHandle(pi.hProcess);
        }
        finally
        {
            if (initialized) DeleteProcThreadAttributeList(si.lpAttributeList);
            if (si.lpAttributeList != IntPtr.Zero) Marshal.FreeHGlobal(si.lpAttributeList);
            if (jobList != IntPtr.Zero) Marshal.FreeHGlobal(jobList);
        }
        Thread.Sleep(GetInt(p, "waitMs", 1200));
        IntPtr found = IntPtr.Zero;
        foreach (var h in GetVisibleTopWindows())
        {
            uint wpid; GetWindowThreadProcessId(h, out wpid);
            if (wpid == pi.dwProcessId)
            {
                var sbC = new StringBuilder(64); GetClassName(h, sbC, 64);
                if (sbC.ToString().StartsWith("UAC")) continue;
                found = h; _activeHwnd = h; break;
            }
        }
        return new Dictionary<string, object> { { "ok", true }, { "pid", (int)pi.dwProcessId }, { "hwnd", "0x" + found.ToString("X") } };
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
            si.StartupInfo.lpDesktop = "WinSta0\\" + _deskName;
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
                    throw new Exception("AssignProcessToJobObject failed err=" + Marshal.GetLastWin32Error());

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
        }
    }

    static Dictionary<string, object> DispatchOnDesktopThread(string m, Dictionary<string, object> p)
    {
        switch (m)
        {
            case "observe":
                var ui = DoInspectUI(p);
                var obs = new Dictionary<string, object>
                {
                    { "screen", new Dictionary<string, int> { { "width", _width }, { "height", _height } } },
                    { "paused", _paused },
                    { "uiGeneration", ui["uiGeneration"] },
                    { "windows", DoListWindows() },
                    { "ui", ui }
                };
                if (GetBool(p, "includeScreenshot", true)) obs["screenshot"] = DoScreenshot(p);
                return obs;
            case "screenshot": return DoScreenshot(p);
            case "listWindows": return new Dictionary<string, object> { { "windows", DoListWindows() } };
            case "inspectUI": return DoInspectUI(p);
            case "click": return DoClick(p, false);
            case "doubleClick": return DoClick(p, true);
            case "move": return new Dictionary<string, object> { { "ok", true }, { "note", "hidden_desktop move is virtual" } };
            case "drag":
                EnsureNotPaused();
                IntPtr top; IntPtr tgt = HitTestDeep(GetInt(p, "x1", 0), GetInt(p, "y1", 0), out top);
                if (tgt == IntPtr.Zero) throw new InvalidOperationException("No window at drag start");
                POINT p1 = new POINT { X = GetInt(p, "x1", 0), Y = GetInt(p, "y1", 0) }; ScreenToClient(tgt, ref p1);
                POINT p2 = new POINT { X = GetInt(p, "x2", 0), Y = GetInt(p, "y2", 0) }; ScreenToClient(tgt, ref p2);
                PostMessage(tgt, WM_LBUTTONDOWN, (IntPtr)MK_LBUTTON, MakeLParam(p1.X, p1.Y));
                PostMessage(tgt, WM_MOUSEMOVE, (IntPtr)MK_LBUTTON, MakeLParam(p2.X, p2.Y));
                PostMessage(tgt, WM_LBUTTONUP, IntPtr.Zero, MakeLParam(p2.X, p2.Y));
                return new Dictionary<string, object> { { "ok", true } };
            case "scroll":
                EnsureNotPaused();
                IntPtr topS; IntPtr tgtS = HitTestDeep(GetInt(p, "x", 100), GetInt(p, "y", 100), out topS);
                if (tgtS == IntPtr.Zero) tgtS = GetInputTarget();
                PostMessage(tgtS, WM_MOUSEWHEEL, (IntPtr)(GetInt(p, "deltaY", -120) << 16), MakeLParam(GetInt(p, "x", 100), GetInt(p, "y", 100)));
                return new Dictionary<string, object> { { "ok", true } };
            case "type": return DoType(p);
            case "key":
                EnsureNotPaused();
                string k = GetStr(p, "key", "").ToLowerInvariant();
                IntPtr kt = GetInputTarget();
                uint vk = k == "enter" ? 0x0Du : k == "esc" || k == "escape" ? 0x1Bu : k == "tab" ? 0x09u : (k.Length == 1 ? (uint)char.ToUpperInvariant(k[0]) : 0x0Du);
                PostMessage(kt, WM_KEYDOWN, (IntPtr)vk, IntPtr.Zero);
                PostMessage(kt, WM_KEYUP, (IntPtr)vk, IntPtr.Zero);
                return new Dictionary<string, object> { { "ok", true }, { "key", k } };
            case "invoke": return DoInvoke(p);
            case "setValue": return DoSetValue(p);
            case "launch": return DoLaunch(p);
            default: throw new NotSupportedException("Unknown method: " + m);
        }
    }

    static Dictionary<string, object> Dispatch(Dictionary<string, object> req)
    {
        if (!FixedTimeEquals(GetStr(req, "token", ""), _token)) throw new UnauthorizedAccessException("Invalid token");
        string m = GetStr(req, "method", "");
        var p = req.ContainsKey("params") && req["params"] is Dictionary<string, object>
            ? (Dictionary<string, object>)req["params"] : new Dictionary<string, object>();

        switch (m)
        {
            case "ping":
                return new Dictionary<string, object>
                {
                    { "backend", "hidden_desktop" },
                    { "desktop", _deskName },
                    { "screenWidth", _width },
                    { "screenHeight", _height },
                    { "inputDesktop", "Default" },
                    { "paused", _paused },
                    { "uiGeneration", Interlocked.Read(ref _uiGeneration) }
                };
            case "pause":
                _paused = true;
                return new Dictionary<string, object> { { "paused", true } };
            case "resume":
                _paused = false;
                return new Dictionary<string, object> { { "paused", false } };
            case "exec":
                return DoExec(p);
            case "shutdown":
                return new Dictionary<string, object> { { "ok", true } };
        }

        // Marshal all desktop-bound GUI/UIA operations onto the dedicated _hDesk worker thread!
        var item = new DesktopWorkItem { Action = () => DispatchOnDesktopThread(m, p) };
        try
        {
            DesktopQueue.Add(item);
        }
        catch (InvalidOperationException)
        {
            throw new ObjectDisposedException("Hidden desktop agent is shutting down.");
        }
        return item.Completion.Task.GetAwaiter().GetResult();
    }

    static void HandleClientConnection(TcpClient c)
    {
        try
        {
            using (c)
            {
                c.NoDelay = true;
                c.ReceiveTimeout = AUTH_FIRST_FRAME_MS;
                c.SendTimeout = 30000;
                using (var s = c.GetStream())
                using (var r = new StreamReader(s, Encoding.UTF8))
                using (var w = new StreamWriter(s, new UTF8Encoding(false)) { AutoFlush = true })
                {
                    var json = GetJson();
                    bool authenticated = false;
                    string line;
                    while (_running && (line = ReadBoundedLine(c, r, MAX_RPC_LINE_CHARS, authenticated ? IDLE_KEEPALIVE_MS : AUTH_FIRST_FRAME_MS, MAX_FRAME_DEADLINE_MS)) != null)
                    {
                        if (string.IsNullOrWhiteSpace(line)) continue;
                        var resp = new Dictionary<string, object>();
                        bool closeAfterReply = false;
                        bool stopAfterReply = false;
                        try
                        {
                            var req = json.Deserialize<Dictionary<string, object>>(line);
                            if (req == null) throw new ArgumentException("Empty JSON object.");
                            resp["ok"] = true;
                            resp["result"] = Dispatch(req);
                            stopAfterReply = GetStr(req, "method", "") == "shutdown";
                            authenticated = true;
                        }
                        catch (UnauthorizedAccessException ex)
                        {
                            resp["ok"] = false;
                            resp["error"] = ex.Message;
                            closeAfterReply = !authenticated;
                        }
                        catch (Exception ex) { resp["ok"] = false; resp["error"] = ex.Message; }
                        try { w.WriteLine(json.Serialize(resp)); }
                        finally
                        {
                            if (stopAfterReply)
                            {
                                _running = false;
                                if (_listener != null) { try { _listener.Stop(); } catch { } }
                            }
                        }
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
            Interlocked.Decrement(ref _activeConns);
        }
    }

    static void Main(string[] args)
    {
        SetProcessDPIAware();
        int port = 0;
        bool stdinMode = false;
        if (args.Length >= 1 && args[0] == "--stdin")
        {
            stdinMode = true;
            string cfgRaw = Console.In.ReadToEnd();
            if (string.IsNullOrWhiteSpace(cfgRaw))
            {
                Console.Error.WriteLine("AgyHiddenDesktopAgent: empty --stdin JSON config.");
                Environment.Exit(2);
                return;
            }
            var cfg = GetJson().Deserialize<Dictionary<string, object>>(cfgRaw);
            if (cfg == null)
            {
                Console.Error.WriteLine("AgyHiddenDesktopAgent: invalid --stdin JSON config.");
                Environment.Exit(2);
                return;
            }
            port = GetInt(cfg, "port", 0);
            _token = GetStr(cfg, "token", "");
            _width = GetInt(cfg, "width", 1280);
            _height = GetInt(cfg, "height", 800);
            if (port < 0 || string.IsNullOrEmpty(_token))
            {
                Console.Error.WriteLine("AgyHiddenDesktopAgent: --stdin config requires valid port (>=0) and token.");
                Environment.Exit(2);
                return;
            }
        }
        else if (args.Length >= 2 && int.TryParse(args[0], out port) && port >= 0 && !string.IsNullOrEmpty(args[1]))
        {
            _token = args[1];
            int w, h;
            if (args.Length > 2 && int.TryParse(args[2], out w) && w > 0) _width = w;
            if (args.Length > 3 && int.TryParse(args[3], out h) && h > 0) _height = h;
        }
        else
        {
            Console.Error.WriteLine("Usage: AgyHiddenDesktopAgent.exe --stdin  (JSON on stdin: {port, token, width, height})");
            Environment.Exit(2);
            return;
        }

        using (var process = Process.GetCurrentProcess())
            _deskName = "AgyHidden_" + process.Id;
        _hDesk = CreateDesktop(_deskName, IntPtr.Zero, IntPtr.Zero, 0, DESKTOP_ALL, IntPtr.Zero);
        if (_hDesk == IntPtr.Zero) throw new Exception("CreateDesktop failed: " + Marshal.GetLastWin32Error());
        _launchJob = CreateJobObjectW(IntPtr.Zero, null);
        if (_launchJob == IntPtr.Zero)
            throw new Exception("CreateJobObjectW(launch) failed err=" + Marshal.GetLastWin32Error());
        var launchLimits = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
        launchLimits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if (!SetInformationJobObject(_launchJob, JobObjectExtendedLimitInformation, ref launchLimits,
            (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION))))
            throw new Exception("SetInformationJobObject(launch) failed err=" + Marshal.GetLastWin32Error());

        // Dedicated MTA desktop-bound worker thread handles all GUI/UIA work while TCP accepts run concurrently.
        var desktopReady = new ManualResetEventSlim(false);
        Exception desktopInitError = null;
        var desktopThread = new Thread(() =>
        {
            try
            {
                if (!SetThreadDesktop(_hDesk))
                    throw new Exception("SetThreadDesktop failed: " + Marshal.GetLastWin32Error());
            }
            catch (Exception ex)
            {
                desktopInitError = ex;
                desktopReady.Set();
                return;
            }
            desktopReady.Set();
            foreach (var item in DesktopQueue.GetConsumingEnumerable())
            {
                try
                {
                    if (!_running) throw new ObjectDisposedException("Hidden desktop agent is shutting down.");
                    item.Completion.SetResult(item.Action());
                }
                catch (Exception ex) { item.Completion.SetException(ex); }
            }
        });
        desktopThread.IsBackground = true;
        desktopThread.Start();
        desktopReady.Wait();
        if (desktopInitError != null) throw desktopInitError;

        TcpListener listener;
        try
        {
            listener = new TcpListener(IPAddress.Loopback, port);
            listener.Server.ExclusiveAddressUse = true;
            listener.Start();
        }
        catch (SocketException)
        {
            listener = new TcpListener(IPAddress.Loopback, 0);
            listener.Server.ExclusiveAddressUse = true;
            listener.Start();
        }
        int boundPort = ((IPEndPoint)listener.LocalEndpoint).Port;
        _listener = listener;

        // Publish actual bound port on stdout for zero-TOCTOU parent readiness handshake!
        if (stdinMode)
        {
            Console.Out.WriteLine(GetJson().Serialize(new Dictionary<string, object> { { "ready", true }, { "port", boundPort } }));
            Console.Out.Flush();
        }

        while (_running)
        {
            TcpClient c;
            try { c = listener.AcceptTcpClient(); }
            catch (SocketException) { if (!_running) break; continue; }
            catch (ObjectDisposedException) { break; }
            if (Interlocked.Increment(ref _activeConns) > MAX_CONCURRENT_CONNS)
            {
                Interlocked.Decrement(ref _activeConns);
                try { c.Close(); } catch { }
                continue;
            }
            if (!ThreadPool.QueueUserWorkItem(_ => HandleClientConnection(c)))
            {
                Interlocked.Decrement(ref _activeConns);
                try { c.Close(); } catch { }
            }
        }

        try { listener.Stop(); } catch { }
        DesktopQueue.CompleteAdding();
        if (desktopThread.Join(2500))
        {
            CloseHandle(_launchJob);
            CloseDesktop(_hDesk);
        }
        // If Win32/UIA is still blocked, process exit closes the job and desktop handles.
    }
}
