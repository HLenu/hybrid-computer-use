using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Automation;

// Ultra-lightweight (<50ms startup, 0MB overhead, no admin needed) Hidden Desktop backend.
// Runs on a dedicated CreateDesktopW desktop and speaks the EXACT SAME JSON-RPC protocol as AgySessionAgent!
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
    struct PROCESS_INFORMATION { public IntPtr hProcess, hThread; public uint dwProcessId, dwThreadId; }
    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)]
    struct POINT { public int X, Y; }

    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateDesktop(string lpszDesktop, IntPtr lpszDevice, IntPtr pDevmode, uint dwFlags, uint dwDesiredAccess, IntPtr lpsa);
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr hDesktop);
    [DllImport("user32.dll")] static extern bool SetThreadDesktop(IntPtr hDesktop);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcess(string app, string cmd, IntPtr pa, IntPtr ta, bool inh, uint flags, IntPtr env, string dir, ref STARTUPINFO si, out PROCESS_INFORMATION pi);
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
    [DllImport("kernel32.dll")] static extern bool TerminateProcess(IntPtr h, uint code);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
    [DllImport("kernel32.dll")] static extern uint GetOEMCP();
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateJobObject(IntPtr lpJobAttributes, string lpName);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateJobObject(IntPtr hJob, uint uExitCode);

    static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = 64 * 1024 * 1024 };
    static readonly Dictionary<string, AutomationElement> RefMap = new Dictionary<string, AutomationElement>();
    static readonly List<uint> LaunchedPids = new List<uint>();

    static IntPtr _hDesk;
    static string _deskName;
    static int _width = 1280, _height = 800;
    static string _token = "";
    static volatile bool _paused = false;
    static volatile bool _running = true;
    static TcpListener _listener = null;
    static IntPtr _activeHwnd = IntPtr.Zero;

    static IntPtr MakeLParam(int x, int y) { return (IntPtr)((y << 16) | (x & 0xFFFF)); }
    static int GetInt(Dictionary<string, object> p, string k, int def) { return p != null && p.ContainsKey(k) && p[k] != null ? Convert.ToInt32(p[k]) : def; }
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

    static Dictionary<string, object> DoScreenshot(Dictionary<string, object> p)
    {
        string savePath = GetStr(p, "savePath", "");
        bool includeBase64 = GetBool(p, "includeBase64", true);
        var wins = GetVisibleTopWindows();
        wins.Reverse(); // paint bottom-to-top Z-order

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
                        bool ok = PrintWindow(h, hdc, PW_RENDERFULLCONTENT);
                        wg.ReleaseHdc(hdc);
                        if (ok) g.DrawImage(wb, r.Left, r.Top);
                    }
                }
            }
            bool needSave = !string.IsNullOrEmpty(savePath);
            string b64 = null;
            if (needSave || includeBase64)
            {
                byte[] pngBytes;
                using (var ms = new MemoryStream())
                {
                    canvas.Save(ms, ImageFormat.Png);
                    pngBytes = ms.ToArray();
                }
                if (needSave)
                {
                    string dir = Path.GetDirectoryName(savePath);
                    if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
                    File.WriteAllBytes(savePath, pngBytes);
                }
                if (includeBase64)
                {
                    b64 = Convert.ToBase64String(pngBytes);
                }
            }
            return new Dictionary<string, object> { { "width", _width }, { "height", _height }, { "path", savePath }, { "base64", b64 } };
        }
    }

    static void WalkUia(AutomationElement el, int depth, int maxDepth, int maxElements, List<Dictionary<string, object>> items)
    {
        if (el == null || depth > maxDepth || items.Count >= maxElements) return;
        string role = "", name = "", autoId = "", cls = "", val = "";
        bool enabled = false;
        System.Windows.Rect rect = System.Windows.Rect.Empty;
        try
        {
            var cur = el.Current;
            role = cur.ControlType != null ? cur.ControlType.ProgrammaticName.Replace("ControlType.", "") : "";
            name = cur.Name ?? ""; autoId = cur.AutomationId ?? ""; cls = cur.ClassName ?? "";
            enabled = cur.IsEnabled; rect = cur.BoundingRectangle;
        }
        catch { return; }

        var patterns = new List<string>();
        try
        {
            foreach (var pat in el.GetSupportedPatterns())
            {
                if (pat.Id == InvokePattern.Pattern.Id) patterns.Add("invoke");
                else if (pat.Id == ValuePattern.Pattern.Id) patterns.Add("setValue");
                else if (pat.Id == ExpandCollapsePattern.Pattern.Id) patterns.Add("expand");
                else if (pat.Id == TogglePattern.Pattern.Id) patterns.Add("toggle");
                else if (pat.Id == SelectionItemPattern.Pattern.Id) patterns.Add("select");
                else if (pat.Id == TextPattern.Pattern.Id) patterns.Add("text");
            }
            object po;
            if (patterns.Contains("setValue") && el.TryGetCurrentPattern(ValuePattern.Pattern, out po))
                val = ((ValuePattern)po).Current.Value ?? "";
            else if (patterns.Contains("text") && (role == "Document" || role == "Edit") && el.TryGetCurrentPattern(TextPattern.Pattern, out po))
                val = ((TextPattern)po).DocumentRange.GetText(200) ?? "";
        }
        catch { }

        if (!rect.IsEmpty && rect.Width > 0 && rect.Height > 0 && (depth == 0 || !string.IsNullOrEmpty(name) || patterns.Count > 0 || role == "Edit" || role == "Document"))
        {
            string refId = "e" + (items.Count + 1);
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
            var c = TreeWalker.ControlViewWalker.GetFirstChild(el);
            while (c != null && items.Count < maxElements) { WalkUia(c, depth + 1, maxDepth, maxElements, items); c = TreeWalker.ControlViewWalker.GetNextSibling(c); }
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
        RefMap.Clear();
        var items = new List<Dictionary<string, object>>();
        string title = "";
        if (target != IntPtr.Zero)
        {
            var sb = new StringBuilder(256); GetWindowText(target, sb, 256); title = sb.ToString();
            AutomationElement root = null;
            try { root = AutomationElement.FromHandle(target); }
            catch { root = null; }
            if (root != null)
                WalkUia(root, 0, GetInt(p, "maxDepth", 5), GetInt(p, "maxElements", 120), items);
        }
        return new Dictionary<string, object> { { "hwnd", "0x" + target.ToString("X") }, { "title", title }, { "elements", items } };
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
        AutomationElement el;
        if (!RefMap.TryGetValue(refId, out el)) throw new KeyNotFoundException("Unknown ref: " + refId);
        object po;
        if (el.TryGetCurrentPattern(InvokePattern.Pattern, out po))
        {
            ((InvokePattern)po).Invoke();
            return new Dictionary<string, object> { { "ok", true }, { "method", "uia.invoke" } };
        }
        // Classic Win32 HMENU bypass if MenuItem!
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

    static Dictionary<string, object> DoSetValue(Dictionary<string, object> p)
    {
        EnsureNotPaused();
        string refId = GetStr(p, "ref", "");
        string val = GetStr(p, "value", "");
        AutomationElement el;
        if (!RefMap.TryGetValue(refId, out el)) throw new KeyNotFoundException("Unknown ref: " + refId);
        object po;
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

    static Dictionary<string, object> DoLaunch(Dictionary<string, object> p)
    {
        EnsureNotPaused();
        string cmd = GetStr(p, "command", "");
        string args = GetStr(p, "args", "");
        string full = string.IsNullOrEmpty(args) ? cmd : (cmd + " " + args);
        var si = new STARTUPINFO { cb = Marshal.SizeOf(typeof(STARTUPINFO)), lpDesktop = "WinSta0\\" + _deskName };
        PROCESS_INFORMATION pi;
        if (!CreateProcess(null, full, IntPtr.Zero, IntPtr.Zero, false, 0, IntPtr.Zero, null, ref si, out pi))
            throw new Exception("CreateProcess failed: " + Marshal.GetLastWin32Error());
        LaunchedPids.Add(pi.dwProcessId);
        CloseHandle(pi.hProcess); CloseHandle(pi.hThread);
        Thread.Sleep(GetInt(p, "waitMs", 1200));
        // Find real main window for this PID (skip UAC/IME overlay windows)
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

    static Thread StartStreamDrain(Stream stream, MemoryStream target)
    {
        var t = new Thread(() =>
        {
            try
            {
                byte[] buf = new byte[8192];
                int n;
                while ((n = stream.Read(buf, 0, buf.Length)) > 0)
                {
                    target.Write(buf, 0, n);
                }
            }
            catch { }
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
        string cwd = GetStr(p, "workingDir", "");
        string trimmed = command.Trim('\r', '\n');

        var psi = new ProcessStartInfo("cmd.exe", "/d /s /c \"" + trimmed + "\"")
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        if (!string.IsNullOrEmpty(cwd)) psi.WorkingDirectory = cwd;

        IntPtr hJob = CreateJobObject(IntPtr.Zero, null);
        bool assignedToJob = false;
        var outMs = new MemoryStream();
        var errMs = new MemoryStream();
        try
        {
            using (var proc = Process.Start(psi))
            {
                if (proc == null) throw new Exception("Failed to start cmd.exe.");
                if (hJob != IntPtr.Zero)
                {
                    try { assignedToJob = AssignProcessToJobObject(hJob, proc.Handle); }
                    catch { assignedToJob = false; }
                }

                Thread tOut = StartStreamDrain(proc.StandardOutput.BaseStream, outMs);
                Thread tErr = StartStreamDrain(proc.StandardError.BaseStream, errMs);

                bool exited = proc.WaitForExit(timeoutMs);
                if (!exited)
                {
                    if (assignedToJob && hJob != IntPtr.Zero)
                        TerminateJobObject(hJob, 1);
                    try { if (!proc.HasExited) proc.Kill(); } catch { }
                    try { proc.WaitForExit(1500); } catch { }
                }

                tOut.Join(2000);
                tErr.Join(2000);

                return new Dictionary<string, object>
                {
                    { "exitCode", exited ? proc.ExitCode : -1 },
                    { "timedOut", !exited },
                    { "stdout", DecodeConsoleBytes(outMs.ToArray()) },
                    { "stderr", DecodeConsoleBytes(errMs.ToArray()) }
                };
            }
        }
        finally
        {
            if (hJob != IntPtr.Zero) CloseHandle(hJob);
            outMs.Dispose();
            errMs.Dispose();
        }
    }

    static Dictionary<string, object> Dispatch(Dictionary<string, object> req)
    {
        if (GetStr(req, "token", "") != _token) throw new UnauthorizedAccessException("Invalid token");
        string m = GetStr(req, "method", "");
        var p = req.ContainsKey("params") && req["params"] is Dictionary<string, object>
            ? (Dictionary<string, object>)req["params"] : new Dictionary<string, object>();
        switch (m)
        {
            case "ping": return new Dictionary<string, object> { { "backend", "hidden_desktop" }, { "desktop", _deskName }, { "screenWidth", _width }, { "screenHeight", _height }, { "inputDesktop", "Default" }, { "paused", _paused } };
            case "observe":
                var obs = new Dictionary<string, object> { { "screen", new Dictionary<string, int> { { "width", _width }, { "height", _height } } }, { "paused", _paused }, { "windows", DoListWindows() }, { "ui", DoInspectUI(p) } };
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
            case "exec": return DoExec(p);
            case "pause": _paused = true; return new Dictionary<string, object> { { "paused", true } };
            case "resume": _paused = false; return new Dictionary<string, object> { { "paused", false } };
            case "shutdown":
                _running = false;
                if (_listener != null) { try { _listener.Stop(); } catch { } }
                return new Dictionary<string, object> { { "ok", true } };
            default: throw new NotSupportedException("Unknown method: " + m);
        }
    }

    static void Main(string[] args)
    {
        SetProcessDPIAware();
        int port = 0;
        if (args.Length >= 1 && args[0] == "--stdin")
        {
            string cfgRaw = Console.In.ReadToEnd();
            if (string.IsNullOrWhiteSpace(cfgRaw))
            {
                Console.Error.WriteLine("AgyHiddenDesktopAgent: empty --stdin JSON config.");
                Environment.Exit(2);
                return;
            }
            var cfg = Json.Deserialize<Dictionary<string, object>>(cfgRaw);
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
            if (port <= 0 || string.IsNullOrEmpty(_token))
            {
                Console.Error.WriteLine("AgyHiddenDesktopAgent: --stdin config requires valid port and token.");
                Environment.Exit(2);
                return;
            }
        }
        else if (args.Length >= 2 && int.TryParse(args[0], out port) && port > 0 && !string.IsNullOrEmpty(args[1]))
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

        _deskName = "AgyHidden_" + Process.GetCurrentProcess().Id;
        _hDesk = CreateDesktop(_deskName, IntPtr.Zero, IntPtr.Zero, 0, DESKTOP_ALL, IntPtr.Zero);
        if (_hDesk == IntPtr.Zero) throw new Exception("CreateDesktop failed: " + Marshal.GetLastWin32Error());

        // Run TCP server inside a clean MTA worker thread bound to _hDesk!
        var t = new Thread(() =>
        {
            if (!SetThreadDesktop(_hDesk)) throw new Exception("SetThreadDesktop failed: " + Marshal.GetLastWin32Error());
            var listener = new TcpListener(IPAddress.Loopback, port);
            listener.Start();
            _listener = listener;
            while (_running)
            {
                TcpClient c;
                try { c = listener.AcceptTcpClient(); }
                catch (SocketException) { if (!_running) break; continue; }
                catch (ObjectDisposedException) { break; }

                try
                {
                    using (c)
                    {
                        c.NoDelay = true;
                        c.ReceiveTimeout = 30000;
                        c.SendTimeout = 30000;
                        using (var s = c.GetStream())
                        using (var r = new StreamReader(s, Encoding.UTF8))
                        using (var w = new StreamWriter(s, new UTF8Encoding(false)) { AutoFlush = true })
                        {
                            string line;
                            while (_running && (line = r.ReadLine()) != null)
                            {
                                if (string.IsNullOrWhiteSpace(line)) continue;
                                var resp = new Dictionary<string, object>();
                                try
                                {
                                    var req = Json.Deserialize<Dictionary<string, object>>(line);
                                    if (req == null) throw new ArgumentException("Empty JSON object.");
                                    resp["ok"] = true;
                                    resp["result"] = Dispatch(req);
                                }
                                catch (Exception ex) { resp["ok"] = false; resp["error"] = ex.Message; }
                                w.WriteLine(Json.Serialize(resp));
                            }
                        }
                    }
                }
                catch (IOException) { }
                catch (SocketException) { }
                catch (ObjectDisposedException) { }
            }
            try { listener.Stop(); } catch { }
        });
        t.Start();
        t.Join();

        foreach (uint pid in LaunchedPids)
        {
            try { Process.GetProcessById((int)pid).Kill(); } catch { }
        }
        Thread.Sleep(200);
        CloseDesktop(_hDesk);
    }
}
