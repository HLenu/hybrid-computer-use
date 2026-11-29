using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Automation;

class Exp1CEdgePostMsg
{
    const uint DESKTOP_ALL = 0x01FF;
    const uint PW_RENDERFULLCONTENT = 0x00000002;
    const uint WM_CHAR = 0x0102;
    const uint WM_KEYDOWN = 0x0100;
    const uint WM_KEYUP = 0x0101;
    const uint WM_MOUSEMOVE = 0x0200;
    const uint WM_LBUTTONDOWN = 0x0201;
    const uint WM_LBUTTONUP = 0x0202;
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

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateDesktop(string lpszDesktop, IntPtr lpszDevice, IntPtr pDevmode, uint dwFlags, uint dwDesiredAccess, IntPtr lpsa);
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr hDesktop);
    [DllImport("user32.dll")] static extern bool SetThreadDesktop(IntPtr hDesktop);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcess(string app, string cmd, IntPtr pa, IntPtr ta, bool inh, uint flags, IntPtr env, string dir, ref STARTUPINFO si, out PROCESS_INFORMATION pi);
    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool EnumDesktopWindows(IntPtr hDesktop, EnumWindowsProc lpfn, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hWnd, StringBuilder sb, int n);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
    [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr hWnd, ref POINT pt);
    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string cls, string win);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("kernel32.dll")] static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr hObject);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();

    static IntPtr MakeLParam(int x, int y) { return (IntPtr)((y << 16) | (x & 0xFFFF)); }

    static void Capture(IntPtr hwnd, string outPath)
    {
        RECT r; GetWindowRect(hwnd, out r);
        using (var bmp = new Bitmap(Math.Max(1, r.Right - r.Left), Math.Max(1, r.Bottom - r.Top), PixelFormat.Format32bppArgb))
        using (var g = Graphics.FromImage(bmp))
        {
            IntPtr hdc = g.GetHdc();
            PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT);
            g.ReleaseHdc(hdc);
            bmp.Save(outPath, ImageFormat.Png);
        }
    }

    static void Main()
    {
        SetProcessDPIAware();
        string outDir = @"<REPO_ROOT>\experiments\exp1_hidden_desktop";
        string deskName = "AgyExp1C_" + Process.GetCurrentProcess().Id;
        IntPtr hDesk = CreateDesktop(deskName, IntPtr.Zero, IntPtr.Zero, 0, DESKTOP_ALL, IntPtr.Zero);
        string edgeProfile = Path.Combine(outDir, "edge_profile_c");
        Directory.CreateDirectory(edgeProfile);
        string testHtml = "file:///<REPO_ROOT>/experiments/exp1_hidden_desktop/test.html";

        PROCESS_INFORMATION pi = default(PROCESS_INFORMATION);
        var si = new STARTUPINFO { cb = Marshal.SizeOf(typeof(STARTUPINFO)), lpDesktop = "WinSta0\\" + deskName };
        CreateProcess(null, "\"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe\" --user-data-dir=\"" + edgeProfile + "\" --no-first-run --new-window --window-size=1000,700 " + testHtml, IntPtr.Zero, IntPtr.Zero, false, 0, IntPtr.Zero, null, ref si, out pi);
        Thread.Sleep(4000);

        try
        {
            var worker = new Thread(() =>
            {
                SetThreadDesktop(hDesk);
                IntPtr edgeHwnd = IntPtr.Zero;
                EnumDesktopWindows(hDesk, (h, l) =>
                {
                    if (!IsWindowVisible(h)) return true;
                    var t = new StringBuilder(256); var c = new StringBuilder(256);
                    GetWindowText(h, t, 256); GetClassName(h, c, 256);
                    if (c.ToString().StartsWith("Chrome_WidgetWin") && t.ToString().Contains("AGY")) edgeHwnd = h;
                    return true;
                }, IntPtr.Zero);

                if (edgeHwnd == IntPtr.Zero) { Console.WriteLine("Edge window not found"); return; }
                IntPtr renderHwnd = FindWindowEx(edgeHwnd, IntPtr.Zero, "Chrome_RenderWidgetHostHWND", null);
                Console.WriteLine("edgeHwnd=0x" + edgeHwnd.ToString("X") + " renderHwnd=0x" + renderHwnd.ToString("X"));

                // Find DOM input & button by AutomationId via UIA
                var root = AutomationElement.FromHandle(edgeHwnd);
                var txt = root.FindFirst(TreeScope.Descendants, new PropertyCondition(AutomationElement.AutomationIdProperty, "txt"));
                var btn = root.FindFirst(TreeScope.Descendants, new PropertyCondition(AutomationElement.AutomationIdProperty, "btn"));
                Console.WriteLine("txt found=" + (txt != null) + (txt != null ? " rect=" + txt.Current.BoundingRectangle : ""));
                Console.WriteLine("btn found=" + (btn != null) + (btn != null ? " rect=" + btn.Current.BoundingRectangle : ""));

                if (btn != null)
                {
                    IntPtr target = renderHwnd != IntPtr.Zero ? renderHwnd : edgeHwnd;
                    var br = btn.Current.BoundingRectangle;
                    // Input box is directly to the left of the Click Me button
                    POINT pt = new POINT { X = (int)(br.Left - 200), Y = (int)(br.Top + br.Height / 2) };
                    ScreenToClient(target, ref pt);
                    Console.WriteLine("[PostMessage] click input client=(" + pt.X + "," + pt.Y + ")");
                    PostMessage(target, WM_MOUSEMOVE, IntPtr.Zero, MakeLParam(pt.X, pt.Y));
                    PostMessage(target, WM_LBUTTONDOWN, (IntPtr)MK_LBUTTON, MakeLParam(pt.X, pt.Y));
                    PostMessage(target, WM_LBUTTONUP, IntPtr.Zero, MakeLParam(pt.X, pt.Y));
                    Thread.Sleep(300);
                    foreach (char ch in "HELLO_POSTMSG")
                        PostMessage(target, WM_CHAR, (IntPtr)ch, IntPtr.Zero);
                    Thread.Sleep(300);

                    POINT pb = new POINT { X = (int)(br.Left + br.Width / 2), Y = (int)(br.Top + br.Height / 2) };
                    ScreenToClient(target, ref pb);
                    Console.WriteLine("[PostMessage] click btn client=(" + pb.X + "," + pb.Y + ")");
                    PostMessage(target, WM_MOUSEMOVE, IntPtr.Zero, MakeLParam(pb.X, pb.Y));
                    PostMessage(target, WM_LBUTTONDOWN, (IntPtr)MK_LBUTTON, MakeLParam(pb.X, pb.Y));
                    PostMessage(target, WM_LBUTTONUP, IntPtr.Zero, MakeLParam(pb.X, pb.Y));
                    Thread.Sleep(500);

                    var status = root.FindFirst(TreeScope.Descendants, new PropertyCondition(AutomationElement.AutomationIdProperty, "status"));
                    Console.WriteLine("[RESULT] status text after PostMessage='" + (status != null ? status.Current.Name : "<null>") + "'");
                    Capture(edgeHwnd, Path.Combine(outDir, "exp1c_edge_postmsg.png"));
                }
            });
            worker.Start();
            worker.Join(15000);
        }
        finally
        {
            if (pi.hProcess != IntPtr.Zero) { TerminateProcess(pi.hProcess, 0); CloseHandle(pi.hProcess); CloseHandle(pi.hThread); }
            var psi = new ProcessStartInfo("powershell", "-NoProfile -Command \"Get-CimInstance Win32_Process -Filter \\\"Name='msedge.exe'\\\" | Where-Object { $_.CommandLine -like '*edge_profile_c*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }\"") { CreateNoWindow = true, UseShellExecute = false };
            Process.Start(psi).WaitForExit(5000);
            Thread.Sleep(300);
            CloseDesktop(hDesk);
        }
    }
}
