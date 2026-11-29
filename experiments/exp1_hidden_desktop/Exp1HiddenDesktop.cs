using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Automation;

class Exp1HiddenDesktop
{
    const uint DESKTOP_ALL = 0x01FF;
    const uint PW_RENDERFULLCONTENT = 0x00000002;
    const uint WM_CHAR = 0x0102;
    const uint WM_KEYDOWN = 0x0100;
    const uint WM_KEYUP = 0x0101;
    const uint WM_LBUTTONDOWN = 0x0201;
    const uint WM_LBUTTONUP = 0x0202;
    const uint WM_CLOSE = 0x0010;
    const int SW_SHOW = 5;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFO
    {
        public int cb;
        public string lpReserved;
        public string lpDesktop;
        public string lpTitle;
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

    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    struct POINT { public int X, Y; }

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateDesktop(string lpszDesktop, IntPtr lpszDevice, IntPtr pDevmode, uint dwFlags, uint dwDesiredAccess, IntPtr lpsa);

    [DllImport("user32.dll", SetLastError = true)]
    static extern bool CloseDesktop(IntPtr hDesktop);

    [DllImport("user32.dll", SetLastError = true)]
    static extern bool SetThreadDesktop(IntPtr hDesktop);

    [DllImport("user32.dll", SetLastError = true)]
    static extern IntPtr GetThreadDesktop(uint dwThreadId);

    [DllImport("kernel32.dll")]
    static extern uint GetCurrentThreadId();

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcess(
        string lpApplicationName, string lpCommandLine,
        IntPtr lpProcessAttributes, IntPtr lpThreadAttributes,
        bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment,
        string lpCurrentDirectory, ref STARTUPINFO lpStartupInfo,
        out PROCESS_INFORMATION lpProcessInformation);

    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    static extern bool EnumDesktopWindows(IntPtr hDesktop, EnumWindowsProc lpfn, IntPtr lParam);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);

    [DllImport("user32.dll")]
    static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

    [DllImport("user32.dll")]
    static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);

    [DllImport("user32.dll")]
    static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    static extern bool GetCursorPos(out POINT lpPoint);

    [DllImport("user32.dll")]
    static extern IntPtr FindWindowEx(IntPtr hwndParent, IntPtr hwndChildAfter, string lpszClass, string lpszWindow);

    [DllImport("user32.dll")]
    static extern bool PostMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern IntPtr SendMessage(IntPtr hWnd, uint Msg, IntPtr wParam, StringBuilder lParam);

    [DllImport("user32.dll")]
    static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("kernel32.dll")]
    static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);

    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr hObject);

    static IntPtr LaunchOnDesktop(string desktopName, string cmdLine, out PROCESS_INFORMATION pi)
    {
        var si = new STARTUPINFO();
        si.cb = Marshal.SizeOf(si);
        si.lpDesktop = "WinSta0\\" + desktopName;
        bool ok = CreateProcess(null, cmdLine, IntPtr.Zero, IntPtr.Zero, false, 0, IntPtr.Zero, null, ref si, out pi);
        if (!ok) throw new Exception("CreateProcess failed: " + Marshal.GetLastWin32Error());
        return pi.hProcess;
    }

    static void CaptureWindow(IntPtr hwnd, string outPath)
    {
        RECT r;
        GetWindowRect(hwnd, out r);
        int w = Math.Max(1, r.Right - r.Left);
        int h = Math.Max(1, r.Bottom - r.Top);
        using (var bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb))
        using (var g = Graphics.FromImage(bmp))
        {
            IntPtr hdc = g.GetHdc();
            bool ok = PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT);
            g.ReleaseHdc(hdc);
            bmp.Save(outPath, ImageFormat.Png);
            Console.WriteLine("  PrintWindow(" + hwnd + ", " + w + "x" + h + ") -> ok=" + ok + " saved=" + outPath);
        }
    }

    static void Main(string[] args)
    {
        string outDir = @"<REPO_ROOT>\experiments\exp1_hidden_desktop";
        Directory.CreateDirectory(outDir);

        // Record host foreground & cursor BEFORE
        IntPtr hostFgBefore = GetForegroundWindow();
        POINT hostCursorBefore;
        GetCursorPos(out hostCursorBefore);
        Console.WriteLine("[HOST BEFORE] fg=0x" + hostFgBefore.ToString("X") + " cursor=(" + hostCursorBefore.X + "," + hostCursorBefore.Y + ")");

        string deskName = "AgyExp1_" + Process.GetCurrentProcess().Id;
        IntPtr hDesk = CreateDesktop(deskName, IntPtr.Zero, IntPtr.Zero, 0, DESKTOP_ALL, IntPtr.Zero);
        if (hDesk == IntPtr.Zero)
        {
            Console.WriteLine("CreateDesktop FAILED: " + Marshal.GetLastWin32Error());
            return;
        }
        Console.WriteLine("[OK] Created hidden desktop: " + deskName + " handle=0x" + hDesk.ToString("X"));

        PROCESS_INFORMATION piNote = default(PROCESS_INFORMATION);
        PROCESS_INFORMATION piEdge = default(PROCESS_INFORMATION);
        try
        {
            LaunchOnDesktop(deskName, @"C:\Windows\System32\notepad.exe", out piNote);
            Console.WriteLine("[OK] Launched notepad.exe PID=" + piNote.dwProcessId);

            // Also test a modern Chromium app (Edge) with isolated profile!
            string edgeProfile = Path.Combine(outDir, "edge_profile");
            Directory.CreateDirectory(edgeProfile);
            string edgeCmd = "\"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe\" --user-data-dir=\"" + edgeProfile + "\" --no-first-run --new-window about:blank";
            if (File.Exists(@"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"))
            {
                LaunchOnDesktop(deskName, edgeCmd, out piEdge);
                Console.WriteLine("[OK] Launched msedge.exe PID=" + piEdge.dwProcessId);
            }

            Thread.Sleep(2500);

            // Run worker thread attached to hidden desktop
            var worker = new Thread(() =>
            {
                bool setOk = SetThreadDesktop(hDesk);
                Console.WriteLine("[WORKER] SetThreadDesktop -> " + setOk + " err=" + Marshal.GetLastWin32Error());

                IntPtr notepadHwnd = IntPtr.Zero;
                IntPtr edgeHwnd = IntPtr.Zero;

                EnumDesktopWindows(hDesk, (h, l) =>
                {
                    if (!IsWindowVisible(h)) return true;
                    var sbTitle = new StringBuilder(256);
                    var sbClass = new StringBuilder(256);
                    GetWindowText(h, sbTitle, 256);
                    GetClassName(h, sbClass, 256);
                    uint pid;
                    GetWindowThreadProcessId(h, out pid);
                    RECT r;
                    GetWindowRect(h, out r);
                    Console.WriteLine("  [WIN] hwnd=0x" + h.ToString("X") + " pid=" + pid + " class=" + sbClass + " rect=(" + r.Left + "," + r.Top + "," + r.Right + "," + r.Bottom + ") title=" + sbTitle);
                    if (sbClass.ToString() == "Notepad") notepadHwnd = h;
                    if (sbClass.ToString().StartsWith("Chrome_WidgetWin") && (r.Right - r.Left) > 200) edgeHwnd = h;
                    return true;
                }, IntPtr.Zero);

                // 1) Test PostMessage typing into Notepad Edit child
                if (notepadHwnd != IntPtr.Zero)
                {
                    IntPtr editHwnd = FindWindowEx(notepadHwnd, IntPtr.Zero, "Edit", null);
                    Console.WriteLine("[NOTEPAD] editHwnd=0x" + editHwnd.ToString("X"));
                    if (editHwnd != IntPtr.Zero)
                    {
                        foreach (char c in "Hello from Hidden Desktop (PostMessage)!")
                        {
                            PostMessage(editHwnd, WM_CHAR, (IntPtr)c, IntPtr.Zero);
                        }
                        Thread.Sleep(400);
                    }
                    CaptureWindow(notepadHwnd, Path.Combine(outDir, "notepad_postmsg.png"));

                    // 2) Test UIA on hidden desktop!
                    try
                    {
                        var el = AutomationElement.FromHandle(notepadHwnd);
                        Console.WriteLine("[UIA] FromHandle(notepad) -> Name='" + el.Current.Name + "' ControlType=" + el.Current.ControlType.ProgrammaticName);
                        var editEl = el.FindFirst(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document));
                        if (editEl == null)
                            editEl = el.FindFirst(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit));
                        if (editEl != null)
                        {
                            Console.WriteLine("[UIA] Found text element: " + editEl.Current.ControlType.ProgrammaticName + " Class=" + editEl.Current.ClassName);
                            object patObj;
                            if (editEl.TryGetCurrentPattern(TextPattern.Pattern, out patObj))
                            {
                                var tp = (TextPattern)patObj;
                                Console.WriteLine("[UIA] TextPattern readback: '" + tp.DocumentRange.GetText(-1).Trim() + "'");
                            }
                            if (editEl.TryGetCurrentPattern(ValuePattern.Pattern, out patObj))
                            {
                                var vp = (ValuePattern)patObj;
                                vp.SetValue("Hello from UIA ValuePattern on Hidden Desktop!");
                                Thread.Sleep(300);
                                Console.WriteLine("[UIA] ValuePattern SetValue succeeded! New Value='" + vp.Current.Value + "'");
                                CaptureWindow(notepadHwnd, Path.Combine(outDir, "notepad_uia.png"));
                            }
                            else
                            {
                                Console.WriteLine("[UIA] ValuePattern NOT supported on Notepad Edit.");
                            }
                        }
                        // Try finding a MenuItem via UIA
                        var menuItems = el.FindAll(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuItem));
                        Console.WriteLine("[UIA] MenuItems count=" + menuItems.Count);
                        if (menuItems.Count > 0)
                        {
                            Console.WriteLine("[UIA] First MenuItem='" + menuItems[0].Current.Name + "'");
                            object ep;
                            if (menuItems[0].TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out ep))
                            {
                                ((ExpandCollapsePattern)ep).Expand();
                                Thread.Sleep(400);
                                CaptureWindow(notepadHwnd, Path.Combine(outDir, "notepad_menu_expanded.png"));
                                Console.WriteLine("[UIA] Expanded menu '" + menuItems[0].Current.Name + "'");
                            }
                        }
                    }
                    catch (Exception ex)
                    {
                        Console.WriteLine("[UIA ERROR] " + ex.GetType().Name + ": " + ex.Message);
                    }
                }

                // 3) Test capturing Edge (Chromium) on hidden desktop!
                if (edgeHwnd != IntPtr.Zero)
                {
                    CaptureWindow(edgeHwnd, Path.Combine(outDir, "edge_hidden.png"));
                    try
                    {
                        var edgeEl = AutomationElement.FromHandle(edgeHwnd);
                        Console.WriteLine("[UIA EDGE] Name='" + edgeEl.Current.Name + "'");
                    }
                    catch (Exception ex)
                    {
                        Console.WriteLine("[UIA EDGE ERROR] " + ex.GetType().Name + ": " + ex.Message);
                    }
                }
                else
                {
                    Console.WriteLine("[EDGE] No visible Chrome_WidgetWin found on hidden desktop!");
                }
            });
            worker.SetApartmentState(ApartmentState.STA);
            worker.Start();
            worker.Join(15000);

            // Check host foreground & cursor AFTER
            IntPtr hostFgAfter = GetForegroundWindow();
            POINT hostCursorAfter;
            GetCursorPos(out hostCursorAfter);
            Console.WriteLine("[HOST AFTER ] fg=0x" + hostFgAfter.ToString("X") + " cursor=(" + hostCursorAfter.X + "," + hostCursorAfter.Y + ")");
            Console.WriteLine("[HOST CHECK] fg_unchanged=" + (hostFgBefore == hostFgAfter) + " cursor_unchanged=" + (hostCursorBefore.X == hostCursorAfter.X && hostCursorBefore.Y == hostCursorAfter.Y));
        }
        finally
        {
            if (piNote.hProcess != IntPtr.Zero) { TerminateProcess(piNote.hProcess, 0); CloseHandle(piNote.hProcess); CloseHandle(piNote.hThread); }
            if (piEdge.hProcess != IntPtr.Zero)
            {
                // kill all msedge children using that user-data-dir
                foreach (var p in Process.GetProcessesByName("msedge"))
                {
                    try { if (p.Id == piEdge.dwProcessId) p.Kill(); } catch { }
                }
                TerminateProcess(piEdge.hProcess, 0); CloseHandle(piEdge.hProcess); CloseHandle(piEdge.hThread);
            }
            Thread.Sleep(500);
            bool closed = CloseDesktop(hDesk);
            Console.WriteLine("[CLEANUP] CloseDesktop -> " + closed);
        }
    }
}
