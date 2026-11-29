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

        // Compact dark badge next to cursor ring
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

// In-Session Agent Daemon for ChildSessionBackend.
// Runs inside the isolated Windows Session on WinSta0\Default as a least-privilege Standard User.
// Supports both:
//   1) Zero-SYSTEM watch mode: AgySessionAgent.exe --watch <bootJsonPath> (auto-started once per logon via non-SYSTEM AtLogOn task)
//   2) Direct mode:            AgySessionAgent.exe <port> <token>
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
    static extern IntPtr CreateJobObject(IntPtr lpJobAttributes, string lpName);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateJobObject(IntPtr hJob, uint uExitCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr hObject);

    [ThreadStatic]
    static JavaScriptSerializer _tlsJson;
    static JavaScriptSerializer GetJson()
    {
        if (_tlsJson == null) _tlsJson = new JavaScriptSerializer { MaxJsonLength = 64 * 1024 * 1024 };
        return _tlsJson;
    }

    static readonly Dictionary<string, AutomationElement> RefMap = new Dictionary<string, AutomationElement>();
    static readonly object SyncLock = new object();
    static int _generation = 0;
    static TcpListener _activeListener = null;
    static volatile bool _paused = false;
    static volatile bool _running = true;
    static volatile bool _cursorOverlayEnabled = true;
    static volatile bool _watchMode = false;
    static volatile string _token = "";
    static volatile string _workspaceDir = "";
    static AgyCursorOverlayForm _cursorForm = null;
    static readonly ManualResetEventSlim _cursorReady = new ManualResetEventSlim(false);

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
            var handle = form.Handle; // Force handle creation on UI thread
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
        if (!_cursorOverlayEnabled || _cursorForm == null || _paused) return;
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

    static void EnsureNotPaused()
    {
        if (_paused) throw new InvalidOperationException("Computer is paused. Call resume() before sending actions.");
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
            { "sessionId", Process.GetCurrentProcess().SessionId },
            { "pid", Process.GetCurrentProcess().Id },
            { "user", Environment.UserName },
            { "isAdmin", IsCurrentUserAdmin() },
            { "bootMode", _watchMode ? "auto_watch" : "direct" },
            { "workspaceDir", _workspaceDir },
            { "screenWidth", GetSystemMetrics(0) },
            { "screenHeight", GetSystemMetrics(1) },
            { "inputDesktop", GetInputDesktopName() },
            { "paused", _paused },
            { "cursorOverlay", _cursorOverlayEnabled }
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
                if (depth == 0) continue; // Skip whole window frame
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

    static Dictionary<string, object> DoScreenshot(Dictionary<string, object> p, List<Dictionary<string, object>> somElements = null)
    {
        EnsureDesktopReady();
        string savePath = GetStr(p, "savePath", "");
        bool includeBase64 = GetBool(p, "includeBase64", true);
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

            bool needSave = !string.IsNullOrEmpty(savePath);
            string b64 = null;
            if (needSave || includeBase64)
            {
                byte[] pngBytes;
                using (var ms = new MemoryStream())
                {
                    bmp.Save(ms, ImageFormat.Png);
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
            return new Dictionary<string, object>
            {
                { "width", w },
                { "height", h },
                { "annotated", somElements != null && somElements.Count > 0 },
                { "path", savePath },
                { "base64", b64 }
            };
        }
    }

    static List<string> GetSupportedPatterns(AutomationElement el)
    {
        var list = new List<string>();
        try
        {
            var pats = el.GetSupportedPatterns();
            foreach (var pat in pats)
            {
                if (pat.Id == InvokePattern.Pattern.Id) list.Add("invoke");
                else if (pat.Id == ValuePattern.Pattern.Id) list.Add("setValue");
                else if (pat.Id == ExpandCollapsePattern.Pattern.Id) list.Add("expand");
                else if (pat.Id == TogglePattern.Pattern.Id) list.Add("toggle");
                else if (pat.Id == SelectionItemPattern.Pattern.Id) list.Add("select");
                else if (pat.Id == TextPattern.Pattern.Id) list.Add("text");
            }
        }
        catch { }
        return list;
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
            name = cur.Name ?? "";
            autoId = cur.AutomationId ?? "";
            cls = cur.ClassName ?? "";
            enabled = cur.IsEnabled;
            rect = cur.BoundingRectangle;
            if (name == "AgyCursorOverlay") return;
            if (cur.IsOffscreen && role != "MenuItem" && role != "Menu") return;
        }
        catch { return; }

        var patterns = GetSupportedPatterns(el);
        try
        {
            object patObj;
            if (patterns.Contains("setValue") && el.TryGetCurrentPattern(ValuePattern.Pattern, out patObj))
            {
                val = ((ValuePattern)patObj).Current.Value ?? "";
                if (val.Length > 200) val = val.Substring(0, 200) + "...";
            }
            else if (patterns.Contains("text") && (role == "Document" || role == "Edit") && el.TryGetCurrentPattern(TextPattern.Pattern, out patObj))
            {
                val = ((TextPattern)patObj).DocumentRange.GetText(200) ?? "";
            }
        }
        catch { }

        bool interesting = depth == 0 || !string.IsNullOrEmpty(name) || !string.IsNullOrEmpty(autoId)
            || patterns.Count > 0 || role == "Edit" || role == "Document" || role == "Button" || role == "MenuItem";

        if (interesting && !rect.IsEmpty && rect.Width > 0 && rect.Height > 0)
        {
            string refId = "e" + (items.Count + 1);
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
            var child = walker.GetFirstChild(el);
            while (child != null && items.Count < maxElements)
            {
                WalkUia(child, depth + 1, maxDepth, maxElements, items);
                child = walker.GetNextSibling(child);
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

        RefMap.Clear();
        var items = new List<Dictionary<string, object>>();
        string title = "";
        if (target != IntPtr.Zero)
        {
            var sb = new StringBuilder(256);
            GetWindowText(target, sb, 256);
            title = sb.ToString();
            AutomationElement root = null;
            try { root = AutomationElement.FromHandle(target); }
            catch { root = null; }
            if (root != null)
                WalkUia(root, 0, maxDepth, maxElements, items);
        }
        else
        {
            WalkUia(AutomationElement.RootElement, 0, Math.Min(2, maxDepth), maxElements, items);
        }

        return new Dictionary<string, object>
        {
            { "hwnd", "0x" + target.ToString("X") },
            { "title", title },
            { "elements", items }
        };
    }

    static Dictionary<string, object> DoObserve(Dictionary<string, object> p)
    {
        bool includeScreenshot = GetBool(p, "includeScreenshot", true);
        bool annotate = GetBool(p, "annotate", false);
        var ui = DoInspectUI(p);
        var res = new Dictionary<string, object>
        {
            { "screen", new Dictionary<string, int> { { "width", GetSystemMetrics(0) }, { "height", GetSystemMetrics(1) } } },
            { "paused", _paused },
            { "windows", DoListWindows() },
            { "ui", ui }
        };
        if (includeScreenshot)
        {
            var elements = annotate ? (ui["elements"] as List<Dictionary<string, object>>) : null;
            res["screenshot"] = DoScreenshot(p, elements);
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
        EnsureNotPaused(); EnsureDesktopReady();
        int x = GetInt(p, "x", 0), y = GetInt(p, "y", 0);
        string btn = GetStr(p, "button", "left").ToLowerInvariant();
        uint down = MOUSEEVENTF_LEFTDOWN, up = MOUSEEVENTF_LEFTUP;
        if (btn == "right") { down = MOUSEEVENTF_RIGHTDOWN; up = MOUSEEVENTF_RIGHTUP; }
        else if (btn == "middle") { down = MOUSEEVENTF_MIDDLEDOWN; up = MOUSEEVENTF_MIDDLEUP; }

        MoveAbs(x, y, true);
        Thread.Sleep(30);
        int times = dbl ? 2 : 1;
        for (int i = 0; i < times; i++)
        {
            SendMouseFlags(down);
            Thread.Sleep(25);
            SendMouseFlags(up);
            if (dbl && i == 0) Thread.Sleep(60);
        }
        return new Dictionary<string, object> { { "ok", true }, { "x", x }, { "y", y }, { "double", dbl }, { "button", btn } };
    }

    static Dictionary<string, object> DoMove(Dictionary<string, object> p)
    {
        EnsureNotPaused(); EnsureDesktopReady();
        int x = GetInt(p, "x", 0), y = GetInt(p, "y", 0);
        MoveAbs(x, y, false);
        return new Dictionary<string, object> { { "ok", true }, { "x", x }, { "y", y } };
    }

    static Dictionary<string, object> DoDrag(Dictionary<string, object> p)
    {
        EnsureNotPaused(); EnsureDesktopReady();
        int x1 = GetInt(p, "x1", 0), y1 = GetInt(p, "y1", 0);
        int x2 = GetInt(p, "x2", 0), y2 = GetInt(p, "y2", 0);
        int steps = Math.Max(2, GetInt(p, "steps", 12));
        MoveAbs(x1, y1, true);
        Thread.Sleep(40);
        SendMouseFlags(MOUSEEVENTF_LEFTDOWN);
        for (int i = 1; i <= steps; i++)
        {
            int cx = x1 + (x2 - x1) * i / steps;
            int cy = y1 + (y2 - y1) * i / steps;
            MoveAbs(cx, cy, true);
            Thread.Sleep(15);
        }
        SendMouseFlags(MOUSEEVENTF_LEFTUP);
        return new Dictionary<string, object> { { "ok", true } };
    }

    static Dictionary<string, object> DoScroll(Dictionary<string, object> p)
    {
        EnsureNotPaused(); EnsureDesktopReady();
        if (p.ContainsKey("x") && p.ContainsKey("y"))
        {
            MoveAbs(GetInt(p, "x", 0), GetInt(p, "y", 0), false);
            Thread.Sleep(20);
        }
        int dy = GetInt(p, "deltaY", 0);
        int dx = GetInt(p, "deltaX", 0);
        if (dy != 0) SendMouseFlags(MOUSEEVENTF_WHEEL, unchecked((uint)dy));
        if (dx != 0) SendMouseFlags(MOUSEEVENTF_HWHEEL, unchecked((uint)dx));
        return new Dictionary<string, object> { { "ok", true }, { "deltaY", dy }, { "deltaX", dx } };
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
        if (sent == 0) throw new Exception("SendInput(type) failed err=" + Marshal.GetLastWin32Error());
    }

    static Dictionary<string, object> DoType(Dictionary<string, object> p)
    {
        EnsureNotPaused(); EnsureDesktopReady();
        string text = GetStr(p, "text", "");
        TypeUnicodeRaw(text);
        return new Dictionary<string, object> { { "ok", true }, { "length", text.Length } };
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
        if (sent == 0) throw new Exception("SendInput(key) failed err=" + Marshal.GetLastWin32Error());
    }

    static Dictionary<string, object> DoKey(Dictionary<string, object> p)
    {
        EnsureNotPaused(); EnsureDesktopReady();
        string combo = GetStr(p, "key", "");
        SendKeyCombo(combo);
        return new Dictionary<string, object> { { "ok", true }, { "key", combo } };
    }

    static AutomationElement ResolveRef(string refId)
    {
        AutomationElement el;
        if (!RefMap.TryGetValue(refId, out el))
            throw new KeyNotFoundException("Unknown UI ref '" + refId + "'. Call inspectUI/observe first.");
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
        EnsureNotPaused();
        string refId = GetStr(p, "ref", "");
        var el = ResolveRef(refId);
        HighlightElement(el);
        object patObj;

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
        DoClick(new Dictionary<string, object> { { "x", cx }, { "y", cy } }, false);
        return new Dictionary<string, object> { { "ok", true }, { "ref", refId }, { "method", "fallback.click" }, { "x", cx }, { "y", cy } };
    }

    static Dictionary<string, object> DoSetValue(Dictionary<string, object> p)
    {
        EnsureNotPaused();
        string refId = GetStr(p, "ref", "");
        string value = GetStr(p, "value", "");
        bool replace = GetBool(p, "replace", true);
        var el = ResolveRef(refId);
        HighlightElement(el);
        object patObj;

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
            Thread.Sleep(25);
            SendMouseFlags(MOUSEEVENTF_LEFTDOWN);
            Thread.Sleep(20);
            SendMouseFlags(MOUSEEVENTF_LEFTUP);
            Thread.Sleep(80);
        }
        else
        {
            try { el.SetFocus(); } catch { }
        }
        if (replace)
        {
            SendKeyCombo("Ctrl+A");
            Thread.Sleep(40);
        }
        TypeUnicodeRaw(value);
        return new Dictionary<string, object> { { "ok", true }, { "ref", refId }, { "method", "fallback.focusAndType" } };
    }

    static void ForceForeground(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero) return;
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
                // Light-dismiss Windows 11 Start/Search popup cleanly by clicking target window's title bar (or top-left desktop)
                RECT wr;
                int dx = 8, dy = 8;
                if (GetWindowRect(hwnd, out wr) && (wr.Right - wr.Left) > 80)
                {
                    dx = wr.Left + 48;
                    dy = wr.Top + 14;
                }
                MoveAbs(dx, dy, false);
                Thread.Sleep(25);
                SendMouseFlags(MOUSEEVENTF_LEFTDOWN);
                Thread.Sleep(20);
                SendMouseFlags(MOUSEEVENTF_LEFTUP);
                Thread.Sleep(220);
                fg = GetForegroundWindow();
                fgTid = fg != IntPtr.Zero ? GetWindowThreadProcessId(fg, out fgPid) : 0;
            }
        }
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
        EnsureNotPaused();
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
                        ForceForeground(hwnd);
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
            // On CJK OEM codepages (CP936/950/932/949), accept UTF-8 if any non-ASCII char is >= U+0800 (3+ byte UTF-8, e.g. CJK/symbols).
            // This avoids rare 2-byte GBK pairs (e.g. '木' = 0xC4 0xBE) being misread as Latin-Extended UTF-8.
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

        // Wrap command with /d /s /c "..." so cmd.exe strips ONLY our outer quotes and preserves inner quoted paths with spaces.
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

                // Drain stdout and stderr concurrently as raw bytes to prevent 4KB pipe deadlock and allow accurate encoding detection.
                Thread tOut = StartStreamDrain(proc.StandardOutput.BaseStream, outMs);
                Thread tErr = StartStreamDrain(proc.StandardError.BaseStream, errMs);

                bool exited = proc.WaitForExit(timeoutMs);
                if (!exited)
                {
                    if (assignedToJob && hJob != IntPtr.Zero)
                    {
                        TerminateJobObject(hJob, 1);
                    }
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

    static Dictionary<string, object> Handle(Dictionary<string, object> req, string expectedToken, int myGen)
    {
        if (Thread.VolatileRead(ref _generation) != myGen)
            throw new ObjectDisposedException("Listener generation rotated.");
        string tok = GetStr(req, "token", "");
        if (tok != expectedToken) throw new UnauthorizedAccessException("Invalid token");
        string method = GetStr(req, "method", "");
        var p = req.ContainsKey("params") && req["params"] is Dictionary<string, object>
            ? (Dictionary<string, object>)req["params"]
            : new Dictionary<string, object>();

        // Control commands and shell exec do NOT acquire SyncLock so long-running exec never blocks pause/resume/ping!
        switch (method)
        {
            case "ping": return DoPing();
            case "pause": _paused = true; HideCursor(); return new Dictionary<string, object> { { "paused", true } };
            case "resume": _paused = false; return new Dictionary<string, object> { { "paused", false } };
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
                client.ReceiveTimeout = 30000;
                client.SendTimeout = 30000;
                using (var stream = client.GetStream())
                using (var reader = new StreamReader(stream, Encoding.UTF8))
                using (var writer = new StreamWriter(stream, new UTF8Encoding(false)) { AutoFlush = true })
                {
                    var json = GetJson();
                    string line;
                    while (_running && Thread.VolatileRead(ref _generation) == myGen && (line = reader.ReadLine()) != null)
                    {
                        if (string.IsNullOrWhiteSpace(line)) continue;
                        var resp = new Dictionary<string, object>();
                        try
                        {
                            var req = json.Deserialize<Dictionary<string, object>>(line);
                            if (req == null) throw new ArgumentException("Empty JSON object.");
                            resp["ok"] = true;
                            resp["result"] = Handle(req, expectedToken, myGen);
                        }
                        catch (Exception ex)
                        {
                            resp["ok"] = false;
                            resp["error"] = ex.GetType().Name + ": " + ex.Message;
                        }
                        writer.WriteLine(json.Serialize(resp));
                    }
                }
            }
        }
        catch (IOException) { }
        catch (SocketException) { }
        catch (ObjectDisposedException) { }
        catch { }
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

            ThreadPool.QueueUserWorkItem(_ => HandleClientConnection(client, expectedToken, myGen));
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
                            int port = GetInt(cfg, "agentPort", 0);
                            string tok = GetStr(cfg, "token", "");
                            string wsDir = GetStr(cfg, "workspaceDir", "");
                            if (!string.IsNullOrEmpty(nonce) && nonce != activeNonce && port > 0 && !string.IsNullOrEmpty(tok))
                            {
                                // If reusing the exact same port, stop old listener first before binding.
                                if (activeListener != null && port == activePort)
                                {
                                    Interlocked.Increment(ref _generation);
                                    try { activeListener.Stop(); } catch { }
                                    activeListener = null;
                                    _activeListener = null;
                                    activePort = 0;
                                    activeNonce = "";
                                    if (serveThread != null) { serveThread.Join(2000); serveThread = null; }
                                }

                                // Start new listener BEFORE updating activeNonce so port TOCTOU failures retry cleanly!
                                TcpListener newListener = null;
                                try
                                {
                                    newListener = new TcpListener(IPAddress.Loopback, port);
                                    newListener.Start();
                                }
                                catch
                                {
                                    if (newListener != null) { try { newListener.Stop(); } catch { } }
                                    newListener = null;
                                }

                                if (newListener != null)
                                {
                                    int newGen = Interlocked.Increment(ref _generation);
                                    if (activeListener != null)
                                    {
                                        try { activeListener.Stop(); } catch { }
                                        activeListener = null;
                                    }
                                    if (serveThread != null) { serveThread.Join(2000); serveThread = null; }

                                    lock (SyncLock)
                                    {
                                        _token = tok;
                                        _workspaceDir = wsDir;
                                        _paused = false;
                                        RefMap.Clear();
                                    }
                                    HideCursor();

                                    activeNonce = nonce;
                                    activePort = port;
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
            listener.Start();
            _activeListener = listener;
            try { ServeListener(listener, _token, gen); }
            finally { try { listener.Stop(); } catch { } }
        }
    }
}
